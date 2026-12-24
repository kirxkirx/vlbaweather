"""MRMS's own GRIB2 files (NOAA Open Data on AWS): the newest one, from which ``vlba.frames``
makes the radar frame of the contiguous US, and the radar coverage of each antenna's ring.

The radar check reads the MRMS frame inside the contiguous US and the NWS composites for the
islands. Both write "no radar covers this cell" the same as "no echo" (the frame's palette
index 0, the WMS's transparent pixel), so a radar outage near an antenna would read as
"clear". MRMS's GRIB2 files of the same products keep the two apart: -999 where no radar
covers the cell, -99 where a radar covers it and sees no echo. ``coverage`` reads the file of
the frame's time (or is given it, when the frame was made from it) and counts, per antenna,
the cells of its ring that no radar covers:

* CONUS: ``SeamlessHSR_00.00``, Seamless Hybrid Scan Reflectivity, the product behind IEM's
  ``lcref`` frames (the same 7000 x 3500 grid of 0.01 deg; a file every 2 min, at :00 s;
  0.5 to 4 MB, more with more weather), keyed by the frame's time;
* HAWAII, CARIB (GUAM, ALASKA): ``MergedBaseReflectivityQC_00.50``, the product behind the
  NWS composites (20-60 KB), keyed by the composite's frame time, to the second.

Where the file comes from: NOAA's bucket (``cfg.mrms_url``) first, then, for CONUS, a mirror
(``cfg.mrms_conus_mirror``, a strftime pattern; IEM's archive, which gets the same files
from NCEP directly, byte for byte the bucket's). NOAA's feed to the bucket is not real time
by contract: it fell 25-30 min behind in every domain on 2026-11-10 and stalled for an hour
on 2026-09-11, while IEM had the CONUS files within minutes (on 2026-10-07, 94 min of MRMS's
files reached neither in time). ``newest`` takes the newest file, the mirror's only where the
bucket has no recent one.

For the coverage, in turn: the file of the frame's time from each source; the
nearest file the sources list within ``MAX_SKEW_S`` of that time (coverage changes over
hours, not minutes), or the newest of the last ``2 * MAX_SKEW_S`` when the frame's time is
unknown (a listing page that fails, or answers with no complete listing, leaves a gap, except
a 404 for a mirror directory whose period began less than ``UNBORN_S`` ago: IEM makes a day's
directory with its first file). Failing that too, where ``cfg.radar_coverage_max_lag_s`` allows it (one hour by
default, the user's choice of 2026-11-10; 0 = never: a radar that failed after an older file
reads "clear" until a newer one shows it), the frame's time is known, the frame is no reused
copy and every source listed the window around that time completely without a file in it,
the newest file at most that much older stands in, marked ``older``.

What is read: a file counts only when it is MRMS's file of the product (GRIB2 discipline 209
and the product's parameter, ``PRODUCT_IDS``), its own GRIB2 time is the time its name gives
(to the second) and it decodes; anything else is passed over for the next file, never a
guess. Only grid template 3.0 (regular lat/lon) and data template 5.41 (PNG) are read, which
is what MRMS writes. Decoding needs Pillow only (the CONUS grid takes about 100 MB for a
fraction of a second).

What it costs: a normal run reads one file per domain, as before. A lookup is bounded: every
request has ``REQUEST_TIMEOUT_S`` per attempt and one retry, none starts after
``LOOKUP_DEADLINE_S``, each source gets ``TRIES_PER_SOURCE`` listed files (a host the run
already gave up on, ``HttpSkipped``, costs nothing and counts for nothing), and the mirror is
asked only while ``MIRROR_RESERVE_S`` of the run's budget is left.

``coverage`` never raises on network or data problems; it returns ``{"ok", "error",
"domain", "ts", "url", "source", "older", "behind_s", "note", "sites": {slug: {"cells",
"uncovered", "covered_pct", "echo_cells"}}}``, where ``ts`` is the file's own time,
``source`` "bucket" or "mirror", ``behind_s`` how far the file's time lies before the frame's (before now when the
frame's time is unknown), ``note`` why the bucket's file of the frame's time was not read
when another one was, ``cells`` the grid cells whose centre lies within the ring (the radar
ring check's own great-circle distance), ``uncovered`` those of them no radar covers, a
part of the ring beyond the grid's edge included, ``covered_pct`` rounded down to 0.1 %, and
``echo_cells`` those with an echo of at least ``cfg.radar_dbz`` in the file itself (None
without a limit): a raster that shows no echo where the file has one is no "clear".
"""
from __future__ import annotations

import io
import logging
import math
import re
import struct
import time
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

try:
    from PIL import Image
except Exception:                       # pragma: no cover - optional dependency
    Image = None

from weather import geo, http, util

from . import radarcheck
from .config import MRMS_CONUS_PRODUCT, mirror_name_regex

log = logging.getLogger("vlba.mrms")

PRODUCTS = {"CONUS": MRMS_CONUS_PRODUCT, "HAWAII": "MergedBaseReflectivityQC_00.50",
            "CARIB": "MergedBaseReflectivityQC_00.50", "GUAM": "MergedBaseReflectivityQC_00.50",
            "ALASKA": "MergedBaseReflectivityQC_00.50"}
# MRMS's GRIB2 identity of each product: (discipline, parameter category, parameter number),
# 209 being MRMS's local discipline. Read from the bucket's files on 2026-11-10 (IEM's alike).
PRODUCT_IDS = {MRMS_CONUS_PRODUCT: (209, 8, 8), "MergedBaseReflectivityQC_00.50": (209, 11, 0)}
# the workspaces of the NWS composites (vlba.nwsradar) and their MRMS domains
REGION_DOMAINS = {"hawaii": "HAWAII", "carib": "CARIB", "guam": "GUAM", "alaska": "ALASKA",
                  "conus": "CONUS"}
MAX_SKEW_S = 300                # a file this close to the frame's time stands in for its own
TIME_TOLERANCE_S = 1            # a file's own GRIB2 time against its name's (equal, measured)
LOOKUP_DEADLINE_S = 60          # no request of a lookup starts later than this
REQUEST_TIMEOUT_S = 15          # per attempt, one retry: a dead host costs ~31 s, not ~80
MIRROR_RESERVE_S = 60           # the run's budget the mirror leaves to the rest of the run
TRIES_PER_SOURCE = 2            # listed files fetched per source
UNBORN_S = 900                  # a listing period this new may have no directory yet (IEM's new day)
NO_COVERAGE_MAX = -998.0        # MRMS: -999 = no radar covers the cell (-99: covered, no echo)
# What a file may hold. MRMS's grids are of 0.01 deg (CONUS, 7000 x 3500 = 24.5 million cells)
# and 0.005 deg (the islands); anything finer than CELL_DEG_MIN or a grid of more than
# GRID_CELLS_MAX cells is no MRMS file, and the ring's box is walked in Python cell by cell.
CELL_DEG_MIN, CELL_DEG_MAX = 0.001, 0.1
GRID_CELLS_MAX = 30000000
# The cells of the box around a ring ring_stats may walk: the largest ring the settings allow
# (VLBA_RADAR_KM 300) on the islands' 0.005 deg grid has about 1.25 million (about 1 s); a
# hostile spacing would need hours.
RING_BOX_CELLS_MAX = 2000000
# A gzip'ed file is inflated to at most this many bytes: the CONUS file is 1 to 4 MB inflated
# (measured 2026-11-13 and 2026-12-24), the islands' under 0.1 MB.
INFLATED_MAX = 32 * 1024 * 1024
# ... and inflated this much at a time, so that it holds at most INFLATED_MAX plus a step.
# One call for the whole file would hold it twice from Python 3.10 on: zlib collects the
# output in blocks there and copies them into one at the end.
INFLATE_STEP = 1024 * 1024
# A cell's value counts as radar coverage only within this range: -99 is "covered, no echo",
# MRMS's echoes lie within about -30 .. 80 dBZ (the CONUS file of 2026-11-12 23:32Z: -30 to
# 78.3), -999 is "no coverage". Anything else (another flag, a broken packing) is not coverage.
COVERED_DBZ = (-100.0, 100.0)

_KEY_RE = re.compile(r"<Key>([^<]+)</Key>")
_TRUNCATED_RE = re.compile(r"<IsTruncated>\s*true\s*</IsTruncated>", re.IGNORECASE)
_INDEX_RE = re.compile(r"<title>\s*(?:index of|directory listing)", re.IGNORECASE)
_KEY_TIME_RE = re.compile(r"_(\d{8})-(\d{6})\.grib2(?:\.gz)?$")
_URL_RE = re.compile(r"https?://([^/\s?;)]+)[^\s;)]*")
_clock = time.monotonic         # the lookup's deadline (tests replace it)


# ---- GRIB2 -------------------------------------------------------------------------------------
def _sint(b: bytes) -> int:
    """A GRIB2 signed integer (sign and magnitude, not two's complement)."""
    v = int.from_bytes(b, "big")
    top = 1 << (8 * len(b) - 1)
    return -(v & (top - 1)) if v & top else v


def parse_grib2(raw: bytes) -> Dict[str, Any]:
    """The reference time, the product, the grid, the packing and the PNG payload of the first
    field of a GRIB2 message: ``{"ts", "discipline", "parameter": (category, number) | None,
    "grid": {"ni", "nj", "la1", "lo1", "di", "dj", "scan"}, "drs": {"R", "E", "D", "nbits"},
    "payload"}``. ValueError for anything but a regular lat/lon grid (template 3.0) with
    PNG-packed values (template 5.41) and no bitmap."""
    if len(raw) < 16 or raw[:4] != b"GRIB" or raw[7] != 2:
        raise ValueError("not a GRIB2 message")
    total = int.from_bytes(raw[8:16], "big")
    if total > len(raw):
        raise ValueError("GRIB2 message truncated (%d of %d bytes)" % (len(raw), total))
    out: Dict[str, Any] = {"discipline": raw[6], "parameter": None}
    pos = 16
    while pos + 5 <= total and raw[pos:pos + 4] != b"7777":
        ln = int.from_bytes(raw[pos:pos + 4], "big")
        num = raw[pos + 4]
        if ln < 5 or pos + ln > total:
            raise ValueError("GRIB2 section %d has a bad length (%d)" % (num, ln))
        sec = raw[pos:pos + ln]
        if num == 1 and ln >= 19:
            year = int.from_bytes(sec[12:14], "big")
            try:
                out["ts"] = datetime(year, sec[14], sec[15], sec[16], sec[17], sec[18], tzinfo=timezone.utc)
            except ValueError:
                out["ts"] = None
        elif num == 4 and ln >= 11:
            out["parameter"] = (sec[9], sec[10])
        elif num == 3:
            tmpl = int.from_bytes(sec[12:14], "big")
            if tmpl != 0 or ln < 72:
                raise ValueError("grid template 3.%d (only 3.0, regular lat/lon, is read)" % tmpl)
            basic, sub = int.from_bytes(sec[38:42], "big"), int.from_bytes(sec[42:46], "big")
            unit = 1e-6 if basic in (0, 0xFFFFFFFF) or sub in (0, 0xFFFFFFFF) else basic / float(sub)
            out["grid"] = {"ni": int.from_bytes(sec[30:34], "big"), "nj": int.from_bytes(sec[34:38], "big"),
                           "la1": _sint(sec[46:50]) * unit, "lo1": _sint(sec[50:54]) * unit,
                           "di": int.from_bytes(sec[63:67], "big") * unit,
                           "dj": int.from_bytes(sec[67:71], "big") * unit, "scan": sec[71]}
        elif num == 5:
            tmpl = int.from_bytes(sec[9:11], "big")
            if tmpl != 41 or ln < 21:
                raise ValueError("data template 5.%d (only 5.41, PNG, is read)" % tmpl)
            out["drs"] = {"R": struct.unpack(">f", sec[11:15])[0], "E": _sint(sec[15:17]),
                          "D": _sint(sec[17:19]), "nbits": sec[19]}
            if not math.isfinite(out["drs"]["R"]):
                raise ValueError("GRIB2 reference value %r" % out["drs"]["R"])
        elif num == 6:
            if ln < 6 or sec[5] != 255:
                raise ValueError("a bitmap (only fields without one are read)")
        elif num == 7:
            out["payload"] = bytes(sec[5:])
            break                       # the first field is all MRMS writes
        pos += ln
    missing = [k for k in ("grid", "drs", "payload") if k not in out]
    if missing:
        raise ValueError("GRIB2 message without %s" % ", ".join(missing))
    g = out["grid"]
    if g["ni"] < 1 or g["nj"] < 1 or g["ni"] * g["nj"] > GRID_CELLS_MAX \
            or not CELL_DEG_MIN <= g["di"] <= CELL_DEG_MAX or not CELL_DEG_MIN <= g["dj"] <= CELL_DEG_MAX:
        raise ValueError("GRIB2 grid of %d x %d cells of %g x %g deg" % (g["ni"], g["nj"], g["di"], g["dj"]))
    if g["scan"] not in (0x00, 0x40):
        raise ValueError("GRIB2 scanning mode 0x%02x (only 0x00 and 0x40 are read)" % g["scan"])
    out.setdefault("ts", None)
    return out


def decode(meta: Dict[str, Any]):
    """The PNG payload as a Pillow image of ``ni`` x ``nj`` integer pixels."""
    if Image is None:
        raise ValueError("Pillow is not installed")
    g = meta["grid"]
    # only Pillow's PNG reader sees the payload, and its size and mode are checked from the
    # header before a pixel is decoded; Pillow's own error text holds a memory address
    try:
        im = Image.open(io.BytesIO(meta["payload"]), formats=["PNG"])
    except Exception as e:
        raise ValueError("payload is not PNG (%s)" % type(e).__name__)
    if im.format != "PNG":
        raise ValueError("payload is %s, not PNG" % im.format)
    if im.size != (g["ni"], g["nj"]):
        raise ValueError("PNG of %d x %d for a grid of %d x %d" % (tuple(im.size) + (g["ni"], g["nj"])))
    if im.mode not in ("I", "I;16", "I;16B", "L"):
        raise ValueError("PNG mode %s (a grey scale of 8 or 16 bits is read)" % im.mode)
    im.load()
    return im


def ring_stats(meta: Dict[str, Any], im, lat: float, lon: float, radius_km: float,
               dbz_min: Optional[float] = None) -> Dict[str, Any]:
    """``{"cells", "uncovered", "covered_pct"}`` of the ring of ``radius_km`` around
    (lat, lon), with ``dbz_min`` also ``"echo_cells"``: the ring's covered cells of at least
    ``dbz_min`` dBZ in the file itself. A ring cell beyond the grid's edge counts as
    uncovered, and so does one whose value is no plausible reflectivity (``COVERED_DBZ``).
    ``covered_pct`` is rounded down to 0.1 %, so that it never passes a limit the counts miss.
    ValueError for a packing without finite values, or a ring whose box holds more than
    ``RING_BOX_CELLS_MAX`` cells."""
    g, d = meta["grid"], meta["drs"]
    lo1 = g["lo1"] - 360.0 if g["lo1"] > 180.0 else g["lo1"]
    north_up = not (g["scan"] & 0x40)           # 0x00: rows run north to south
    di, dj, ni, nj = g["di"], g["dj"], g["ni"], g["nj"]
    two_e, ten_d = 2.0 ** d["E"], 10.0 ** d["D"]
    if not (math.isfinite(d["R"]) and 0 < two_e < math.inf and 0 < ten_d < math.inf):
        raise ValueError("GRIB2 packing R %r, E %d, D %d gives no values" % (d["R"], d["E"], d["D"]))
    low, high = COVERED_DBZ
    dlat = radius_km / 110.5 + dj
    dlon = radius_km / (111.3 * max(0.01, math.cos(math.radians(lat)))) + di
    if north_up:
        j0, j1 = math.floor((g["la1"] - (lat + dlat)) / dj), math.ceil((g["la1"] - (lat - dlat)) / dj)
    else:
        j0, j1 = math.floor(((lat - dlat) - g["la1"]) / dj), math.ceil(((lat + dlat) - g["la1"]) / dj)
    i0, i1 = math.floor(((lon - dlon) - lo1) / di), math.ceil(((lon + dlon) - lo1) / di)
    if (j1 - j0 + 1) * (i1 - i0 + 1) > RING_BOX_CELLS_MAX:
        raise ValueError("the ring's box holds %d x %d cells of the grid (at most %d are read)"
                         % (i1 - i0 + 1, j1 - j0 + 1, RING_BOX_CELLS_MAX))
    ci0, ci1, cj0, cj1 = max(0, i0), min(ni - 1, i1), max(0, j0), min(nj - 1, j1)
    vals: List[int] = []
    width = ci1 - ci0 + 1
    if ci0 <= ci1 and cj0 <= cj1:
        vals = radarcheck.pixels(im.crop((ci0, cj0, ci1 + 1, cj1 + 1)))
    cells = uncovered = echo = 0
    for j in range(j0, j1 + 1):
        clat = g["la1"] - j * dj if north_up else g["la1"] + j * dj
        for i in range(i0, i1 + 1):
            if geo.haversine_km(lat, lon, clat, lo1 + i * di) > radius_km:
                continue
            cells += 1
            if not (cj0 <= j <= cj1 and ci0 <= i <= ci1):
                uncovered += 1          # beyond the grid: no radar of this domain
                continue
            # GRIB2's own formula, Y = (R + X * 2**E) / 10**D: a value of exactly the limit
            # (MRMS: R -9990, D 1, so X 10040 is 5.0 dBZ) compares as exactly the limit
            v = (d["R"] + vals[(j - cj0) * width + (i - ci0)] * two_e) / ten_d
            if not low <= v <= high:
                uncovered += 1          # -999 (no radar covers it), or no plausible value
            elif dbz_min is not None and v >= dbz_min:
                echo += 1
    pct = (1000 * (cells - uncovered) // cells) / 10.0 if cells else None
    out: Dict[str, Any] = {"cells": cells, "uncovered": uncovered, "covered_pct": pct}
    if dbz_min is not None:
        out["echo_cells"] = echo
    return out


# ---- the sources -------------------------------------------------------------------------------
def _key(domain: str, product: str, ts: datetime) -> str:
    day = ts.strftime("%Y%m%d")
    return "%s/%s/%s/MRMS_%s_%s.grib2.gz" % (domain, product, day, product, ts.strftime("%Y%m%d-%H%M%S"))


def _hours(start: datetime, end: datetime) -> List[datetime]:
    """The whole hours (UTC) from ``start``'s to ``end``."""
    t = start.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    out = []
    while t <= end:
        out.append(t)
        t += timedelta(hours=1)
    return out


def _bucket_pages(cfg, domain: str, product: str, start: datetime, end: datetime) -> List[Tuple[datetime, str]]:
    """``(the hour, its S3 listing request)`` of the hours from ``start`` to ``end``, one per
    key prefix."""
    out = []
    for t in _hours(start, end):
        prefix = "%s/%s/%s/MRMS_%s_%s" % (domain, product, t.strftime("%Y%m%d"), product, t.strftime("%Y%m%d-%H"))
        out.append((t, "%s/?list-type=2&prefix=%s" % (cfg.mrms_url, quote(prefix, safe="/"))))
    return out


def _bucket_files(cfg, body: str) -> List[Tuple[datetime, str]]:
    """``(time, url)`` of the files an S3 listing page names."""
    out = []
    for key in _KEY_RE.findall(body):
        m = _KEY_TIME_RE.search(key)
        if m:
            try:
                kt = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            out.append((kt, "%s/%s" % (cfg.mrms_url, key)))
    return out


def _bucket_gap(body: str) -> Optional[str]:
    """Why an S3 listing page that came back is no complete listing (None: it is one): an
    error or portal page without S3's root element, or a page that says more keys follow."""
    if "<ListBucketResult" not in body:
        return "a listing page is no S3 listing"
    if _TRUNCATED_RE.search(body):
        return "a listing page is truncated"
    return None


def mirror_pattern(cfg, domain: str) -> str:
    """The strftime pattern of the domain's mirror, "" when it has none (only CONUS can)."""
    pattern = getattr(cfg, "mrms_conus_mirror", "") if domain == "CONUS" else ""
    return pattern if isinstance(pattern, str) else ""


def _mirror_pages(pattern: str, start: datetime, end: datetime) -> List[Tuple[datetime, str]]:
    """``(the first hour it lists, the mirror's index page)`` of the hours from ``start`` to
    ``end``: the directory the pattern gives each hour, narrowed to that hour's names with
    ``?P=`` where the file name holds the hour before the minutes (IEM: 9 KB instead of the
    day's 190 KB; a server that ignores it sends the whole page, which reads the same)."""
    head, _, name = pattern.rpartition("/")
    cut = min([i for i in (name.find("%M"), name.find("%S")) if i >= 0] or [len(name)])
    prefix = name[:cut]
    hourly = all(f in prefix for f in ("%Y", "%m", "%d", "%H"))
    out: List[Tuple[datetime, str]] = []
    for t in _hours(start, end):
        page = t.strftime(head) + "/"
        if hourly:
            page += "?P=" + quote(t.strftime(prefix) + "*", safe="*")
        if page not in (p for _, p in out):
            out.append((t, page))
    return out


def _dir_born(pattern: str, t: datetime) -> Optional[datetime]:
    """The start of the period the directory part of a mirror ``pattern`` names for the hour
    ``t`` (IEM's ``%Y/%m/%d``: its day), the time before which that directory cannot exist;
    None when the directory names no period (it never is "not made yet")."""
    head = pattern.rpartition("/")[0]
    t = t.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    if "%H" in head:
        return t
    if "%d" in head or "%j" in head:
        return t.replace(hour=0)
    if "%m" in head or "%b" in head or "%B" in head:
        return t.replace(day=1, hour=0)
    if "%Y" in head or "%y" in head:
        return t.replace(month=1, day=1, hour=0)
    return None


def _mirror_gap(pattern: str, page: str, body: str) -> Optional[str]:
    """Why a mirror's page that came back is no listing (None: it is one): it names none of
    the pattern's files and does not look like a directory index either (an empty body, an
    error or portal page)."""
    if _INDEX_RE.search(body) or mirror_name_regex(pattern.rpartition("/")[2]).search(body):
        return None
    return "a listing page is no directory index"


def _mirror_files(pattern: str, page: str, body: str) -> List[Tuple[datetime, str]]:
    """``(time, url)`` of the files an index page names. Any page the server writes will do:
    only names the pattern gives are read, never the page's own dates (IEM writes them in US
    Central time, without a zone)."""
    rx = mirror_name_regex(pattern.rpartition("/")[2])
    base = page.split("?", 1)[0]
    out: Dict[str, datetime] = {}
    for m in rx.finditer(body):
        g = m.groupdict()
        try:
            kt = datetime(int(g["Y"]), int(g["m"]), int(g["d"]), int(g["H"]), int(g["M"]), int(g["S"]),
                          tzinfo=timezone.utc)
        except ValueError:
            continue
        out[base + m.group(0)] = kt
    return [(kt, url) for url, kt in out.items()]


def _sources(cfg, domain: str, product: str) -> List[Dict[str, Any]]:
    """Where a file is looked for, in this order: NOAA's bucket, then the domain's mirror if it
    has one. Each ``{"name", "url": time -> url, "pages": (start, end) -> [(the time before
    which the page's directory cannot exist, or None, listing request)], "files": (page, body)
    -> [(time, url)], "gap": (page, body) -> why the page is no complete listing, or None}``.
    S3 lists a prefix without keys as an empty page, so a bucket's page is never "not made
    yet"; the mirror's directory is made with its period's first file."""
    out: List[Dict[str, Any]] = [
        {"name": "bucket", "url": lambda ts: "%s/%s" % (cfg.mrms_url, _key(domain, product, ts)),
         "pages": lambda start, end: [(None, p) for _, p in _bucket_pages(cfg, domain, product, start, end)],
         "files": lambda page, body: _bucket_files(cfg, body),
         "gap": lambda page, body: _bucket_gap(body)}]
    pattern = mirror_pattern(cfg, domain)
    if pattern:
        out.append({"name": "mirror", "url": lambda ts: ts.strftime(pattern),
                    "pages": lambda start, end: [(_dir_born(pattern, t), p)
                                                 for t, p in _mirror_pages(pattern, start, end)],
                    "files": lambda page, body: _mirror_files(pattern, page, body),
                    "gap": lambda page, body: _mirror_gap(pattern, page, body)})
    return out


def _max_lag_s(cfg) -> int:
    v = getattr(cfg, "radar_coverage_max_lag_s", 0)
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0


def _short(e: Any) -> str:
    """An error's text with its URLs cut to their hosts (the frame's time names the file)."""
    return _URL_RE.sub(r"\1", str(e))


def _bad_data() -> Tuple[type, ...]:
    """What a broken or wrong file raises while it is read: Pillow raises SyntaxError for a
    broken PNG chunk, and DecompressionBombError."""
    bomb = getattr(Image, "DecompressionBombError", None) if Image is not None else None
    return (ValueError, OSError, EOFError, zlib.error, struct.error, IndexError, ArithmeticError,
            SyntaxError) + ((bomb,) if isinstance(bomb, type) else ())


def _gunzip(body: bytes) -> bytes:
    """A gzip'ed file inflated, at most ``INFLATED_MAX`` bytes of it: ValueError for one that
    inflates to more, is cut short or has data after its end (zero padding aside)."""
    z = zlib.decompressobj(16 + zlib.MAX_WBITS)       # the gzip wrapper
    parts, size, data = [], 0, body
    while not z.eof:
        piece = z.decompress(data, INFLATE_STEP)
        data = z.unconsumed_tail
        if not piece:                   # nothing more to inflate, and the stream not ended
            break
        size += len(piece)
        if size > INFLATED_MAX:
            raise ValueError("the file inflates to more than %d MB" % (INFLATED_MAX // (1024 * 1024)))
        parts.append(piece)
    if not z.eof:
        raise ValueError("the gzip stream is cut short")
    if z.unused_data.strip(b"\0"):
        raise ValueError("%d bytes after the gzip stream" % len(z.unused_data))
    return b"".join(parts)


def _read(body: bytes, product: str, file_ts: datetime):
    """``(meta, image)`` of a downloaded file when it is MRMS's ``product`` file of ``file_ts``
    (``PRODUCT_IDS``, its own GRIB2 time its name's to the second) and decodes; ValueError, or
    what gzip, zlib or Pillow raise, otherwise."""
    meta = parse_grib2(_gunzip(body) if body[:2] == b"\x1f\x8b" else body)
    want = PRODUCT_IDS.get(product)
    got = (meta.get("discipline"),) + tuple(meta.get("parameter") or (None, None))
    if want is not None and got != want:
        raise ValueError("not MRMS's %s (GRIB2 discipline %s, parameter %s.%s)" % ((product,) + got))
    ts = meta.get("ts")
    if ts is None:
        raise ValueError("the file's own time cannot be read")
    if abs((ts - file_ts).total_seconds()) > TIME_TOLERANCE_S:
        raise ValueError("the file of %s holds the data of %s" % (
            file_ts.strftime("%Y-%m-%d %H:%M:%SZ"), ts.strftime("%Y-%m-%d %H:%M:%SZ")))
    return meta, decode(meta)


class _Lookup:
    """One search for a domain's file: its requests (bounded, see the module docstring), the
    sources it gave up on, the tries each has left and what failed, for the error or the
    note of the result."""

    def __init__(self, cfg, domain: str, product: str):
        self.cfg, self.product = cfg, product
        self.sources = _sources(cfg, domain, product)
        self.deadline = _clock() + LOOKUP_DEADLINE_S
        self.down: Dict[str, str] = {}          # source -> why it is asked nothing more
        self.tries = {s["name"]: 0 for s in self.sources}
        self.pages: Dict[str, Any] = {}         # listing request -> its text, or False
        self.tried = set()
        self.why: List[str] = []
        self.sent = 0                           # requests that went out (not skipped)
        self.failed: Optional[Exception] = None     # why the last request came back empty-handed

    def note(self, name: str, what: Any) -> None:
        text = _short(what)
        self.why.append("%s: %s" % (name, text) if len(self.sources) > 1 else text)

    def get(self, name: str, url: str) -> Optional[bytes]:
        """``url`` from source ``name``, within the lookup's bounds; None when it failed or was
        not sent (noted; a source the run gave up on is asked nothing more). ``failed``: why
        this request came back empty-handed, None when it was never sent."""
        self.failed = None
        if name in self.down:
            return None
        left = self.deadline - _clock()
        if left <= 0:
            self.down[name] = "the lookup's %d s ran out" % LOOKUP_DEADLINE_S
            self.note(name, self.down[name])
            return None
        if name == "mirror":
            budget = http.budget_left()
            if budget is not None and budget < MIRROR_RESERVE_S:
                self.down[name] = "not asked, %d s left of the run's budget" % max(0, int(budget))
                self.note(name, self.down[name])
                return None
        try:
            body = http.get_bytes(url, self.cfg, timeout=max(3.0, min(REQUEST_TIMEOUT_S, left)), retries=1)
        except http.HttpSkipped as e:
            # the host failed earlier, or the budget is spent; with a cause, an attempt went out
            # first and only its retry was refused: that attempt's failure is the news
            self.failed = e
            self.down[name] = _short(e)
            if e.__cause__ is not None:
                self.sent += 1
                self.note(name, "%s, then %s" % (str(e.__cause__) or type(e.__cause__).__name__, e))
            else:
                self.note(name, e)
            return None
        except http.HttpError as e:
            self.failed = e
            self.sent += 1
            self.note(name, e)
            return None
        self.sent += 1
        return body

    def file(self, name: str, url: str, t: datetime, ref: datetime, older: bool, max_lag: int):
        """The file of time ``t`` at ``url``, read and checked, as ``_find``'s result; None
        when it could not be had or is not what it should be (noted)."""
        self.tried.add(url)
        body = self.get(name, url)
        if body is None:
            return None
        try:
            meta, im = _read(body, self.product, t)
            if older and (ref - meta["ts"]).total_seconds() > max_lag:
                raise ValueError("its data lie more than %d s before %s" % (max_lag, ref.strftime("%H:%M:%SZ")))
        except _bad_data() as e:
            self.note(name, "the file of %s: %s: %s" % (t.strftime("%H:%M:%SZ"), type(e).__name__, e))
            return None
        return {"url": url, "source": name, "ref": ref, "older": older, "meta": meta, "im": im,
                "note": "; ".join(dict.fromkeys(self.why)) or None}

    def listed(self, start: datetime, end: datetime, only: Optional[str] = None
               ) -> Tuple[List[Tuple[int, datetime, str, str]], bool]:
        """``([(source order, time, url, source)], complete)`` of the files the sources (or the
        one named ``only``) list from ``start`` to ``end``, each listing page fetched once per
        lookup; ``complete``: every page asked for answered with a complete listing."""
        out = []
        complete = True
        for order, src in enumerate(self.sources):
            name = src["name"]
            if only not in (None, name):
                continue
            for born, page in src["pages"](start, end):
                if page not in self.pages:
                    body = self.get(name, page)
                    text = None if body is None else body.decode("utf-8", "replace")
                    if body is None and _unborn(born, self.failed):
                        self.why.pop()          # IEM makes a day's directory with its first file
                        text = ""
                    elif text is not None:
                        gap = src["gap"](page, text)
                        if gap:
                            self.note(name, gap)
                            text = None
                    self.pages[page] = False if text is None else text
                if self.pages[page] is False:
                    complete = False
                    continue
                out.extend((order, t, url, name) for t, url in src["files"](page, self.pages[page])
                           if start <= t <= end)
        return out, complete

    def first_good(self, found, ref: datetime, older: bool = False, max_lag: int = 0) -> Optional[Dict[str, Any]]:
        """The first file of ``found`` (``listed``) that reads, nearest to ``ref`` first (the
        bucket's on a tie), each source tried ``TRIES_PER_SOURCE`` times at most."""
        for _, order, t, url, name in sorted({(abs((t - ref).total_seconds()), o, t, u, n) for o, t, u, n in found}):
            if url in self.tried or name in self.down or self.tries[name] >= TRIES_PER_SOURCE:
                continue
            sent = self.sent
            got = self.file(name, url, t, ref, older, max_lag)
            if got:
                return got
            if self.sent > sent:
                self.tries[name] += 1   # a request not sent (a host the run gave up on) costs no try
        return None

    def asking(self) -> bool:
        """Whether some source can still be asked for a file."""
        return any(s["name"] not in self.down and self.tries[s["name"]] < TRIES_PER_SOURCE for s in self.sources)

    def nothing(self, what: str) -> http.HttpError:
        """The error of a lookup that found nothing: ``what`` is missing, and why; "not looked
        up: ..." when no request could be sent at all."""
        if self.sent == 0 and self.down:
            return http.HttpError("not looked up: %s" % "; ".join(dict.fromkeys(self.down.values())))
        return http.HttpError("%s%s" % (what, " (%s)" % "; ".join(dict.fromkeys(self.why)) if self.why else ""))


def _unborn(born: Optional[datetime], failed: Optional[Exception]) -> bool:
    """Whether a listing page that answered ``failed`` lists a directory whose period (``born``:
    its start) began only minutes ago (or is still to come), so that it may not exist yet: a
    404 then means "no files yet", not a gap in the listing. Any other failure, a 404 for an
    older period, or a page of no period (None) is one."""
    return born is not None and isinstance(failed, http.HttpError) and not isinstance(failed, http.HttpSkipped) \
        and str(failed).startswith("HTTP 404") \
        and (util.utcnow() - born).total_seconds() < UNBORN_S


def _fmt_s(s: float) -> str:
    return "%g min" % round(s / 60.0, 1)


def _find(cfg, domain: str, product: str, frame_ts: Optional[datetime], allow_older: bool = True) -> Dict[str, Any]:
    """The file of the frame's time, or the one standing in for it, read and checked:
    ``{"url", "source", "ref", "older", "meta", "im", "note"}`` (``ref``: the frame's time,
    or now when that is unknown). HttpError when there is none; "not looked up: ..." when no
    request could be sent at all. See the module docstring for the order."""
    lk = _Lookup(cfg, domain, product)
    max_lag = _max_lag_s(cfg)
    if frame_ts is not None:
        ref = frame_ts.astimezone(timezone.utc).replace(microsecond=0)
        for src in lk.sources:
            got = lk.file(src["name"], src["url"](ref), ref, ref, False, 0)
            if got:
                return got
        near = (ref - timedelta(seconds=MAX_SKEW_S), ref + timedelta(seconds=MAX_SKEW_S))
        what = "no %s file within %d min of %s" % (product, MAX_SKEW_S // 60, ref.strftime("%H:%M:%SZ"))
    else:
        ref = util.utcnow()
        near = (ref - timedelta(seconds=2 * MAX_SKEW_S), ref)
        what = "no %s file of the last %d min" % (product, 2 * MAX_SKEW_S // 60)

    found, complete = lk.listed(*near)
    got = lk.first_good(found, ref)
    if got:
        return got
    if max_lag > MAX_SKEW_S and frame_ts is not None and allow_older:
        # an older file only while the window around the frame's time is known to be empty
        if found:
            lk.why.append("no older file stands in for files near that time that could not be read")
        elif not complete:
            lk.why.append("no older file stands in while the listing near that time is incomplete")
        elif lk.asking():
            older, _ = lk.listed(ref - timedelta(seconds=max_lag), near[0])
            got = lk.first_good([c for c in older if c[1] < near[0]], ref, True, max_lag)
            if got:
                return got
            what += ", nor one up to %s before it" % _fmt_s(max_lag)
    raise lk.nothing(what)


def newest(cfg, domain: str, span_s: float, late_s: float) -> Dict[str, Any]:
    """The newest file of ``domain`` that reads, at most ``span_s`` old, as ``_find`` returns
    one (``ref``: its own time); HttpError when there is none. The mirror is asked only while
    the bucket has none younger than ``late_s``, and an older one counts only when no source
    has one so young."""
    product = PRODUCTS[domain]
    lk = _Lookup(cfg, domain, product)
    now = util.utcnow()
    found: List[Tuple[int, datetime, str, str]] = []
    got = None
    for src in lk.sources:
        found += lk.listed(now - timedelta(seconds=span_s), now, src["name"])[0]
        got = lk.first_good([f for f in found if (now - f[1]).total_seconds() <= late_s], now)
        if got:
            break
    got = got or lk.first_good(found, now)
    if not got:
        raise lk.nothing("no %s file of the last %d min" % (product, span_s // 60))
    note = got["note"]
    if got["source"] != "bucket" and "bucket: " not in (note or ""):    # it answered, but is late
        note = "bucket: no file of the last %d min" % (late_s // 60) + ("; " + note if note else "")
    return dict(got, ref=got["meta"]["ts"], note=note)


def coverage(cfg, domain: str, frame_ts: Optional[datetime], sites: Iterable[dict],
             radius_km: float, allow_older: bool = True, got: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The radar coverage of the ring of ``radius_km`` around each site (``slug``, ``lat``,
    ``lon``) in MRMS's file of ``domain`` of ``frame_ts``, or the one standing in for it;
    ``allow_older`` False for a reused copy of the frame. ``got``: that file, already read
    (``newest``), instead of a lookup. See the module docstring."""
    res: Dict[str, Any] = {"ok": False, "error": None, "domain": domain, "ts": None, "url": None,
                           "source": None, "older": False, "behind_s": None, "note": None, "sites": {}}
    product = PRODUCTS.get(domain)
    if product is None:
        res["error"] = "no MRMS product for the domain %r" % (domain,)
        return res
    dbz = getattr(cfg, "radar_dbz", None)             # the radar check's own limit
    dbz = float(dbz) if isinstance(dbz, (int, float)) and not isinstance(dbz, bool) and math.isfinite(dbz) else None
    try:
        got = got or _find(cfg, domain, product, frame_ts, allow_older)
        meta, im = got["meta"], got["im"]
        res.update(url=got["url"], source=got["source"], ts=meta["ts"], older=bool(got["older"]),
                   behind_s=int(round((got["ref"] - meta["ts"]).total_seconds())), note=got["note"])
        for s in sites:
            stats = ring_stats(meta, im, float(s["lat"]), float(s["lon"]), float(radius_km), dbz)
            stats.setdefault("echo_cells", None)
            res["sites"][str(s.get("slug"))] = stats
        res["ok"] = True
        how = ""
        if res["older"]:
            how = " (an older file: none near the frame's time %s; %s)" % (
                got["ref"].strftime("%H:%M:%SZ"), res["note"] or "")
        elif res["source"] != "bucket":
            how = " (from the %s: %s)" % (res["source"], res["note"] or "the bucket's failed")
        (log.warning if how else log.info)(
            "radar coverage from MRMS %s %s%s: %s", domain, res["ts"].strftime("%H:%M:%SZ"), how,
            ", ".join("%s %s %%" % (k, v["covered_pct"]) for k, v in sorted(res["sites"].items())) or "no site")
    except http.HttpError as e:
        res["error"] = str(e)
    except _bad_data() as e:
        res["error"] = "%s: %s" % (type(e).__name__, e)
    if res["error"]:
        res.update(sites={}, older=False, behind_s=None, note=None)
        log.warning("radar coverage from MRMS %s unavailable: %s", domain, res["error"])
    return res


def site_coverage(cov: Optional[Dict[str, Any]], slug: str) -> Dict[str, Any]:
    """One site's part of a ``coverage`` result, for its radar check: ``{"ok", "error",
    "ts", "cells", "uncovered", "covered_pct", "older", "behind_s", "source"}``."""
    if not isinstance(cov, dict):
        return {"ok": False, "error": "radar coverage not read", "ts": None}
    s = (cov.get("sites") or {}).get(slug)
    if not cov.get("ok") or not isinstance(s, dict):
        return {"ok": False, "error": cov.get("error") or "no coverage for %s" % slug, "ts": cov.get("ts")}
    if s.get("covered_pct") is None:
        return {"ok": False, "error": "the ring holds no grid cell", "ts": cov.get("ts")}
    return dict(s, ok=True, error=None, ts=cov.get("ts"), older=bool(cov.get("older")),
                behind_s=cov.get("behind_s"), source=cov.get("source"))
