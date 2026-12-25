"""Configuration of the VLBA page: the parent's ``weather.config.Config`` (every ``WEATHER_*``
variable keeps its meaning; see ``vlbaweather.env.example``) with other defaults where the VLBA
page differs, plus the ``VLBA_*`` settings of the verdict, the GLM layer and the island radar
(see ``vlbaweather.env.example``).

Sites: ``--sites`` / ``WEATHER_SITES`` / ``WEATHER_SITES_FILE`` work as in the parent (a subset
for tests, or another array); with none of them the built-in list (``vlba.sites``: the ten
VLBA antennas, the VLA and the GBT) is used, which is the normal deployment.

Everything is validated at startup: a malformed value is a ValueError (exit status 2 in the
generator), never a silent default, because a verdict built on a mis-set threshold would be
wrong without anyone noticing.
"""
from __future__ import annotations

import logging
import math
import os
import re
import urllib.parse
from dataclasses import dataclass, fields
from typing import List, Tuple

from weather import alerts as _alerts
from weather.config import (MAX_AGE_S, Config, _env_bool, _env_float, _env_int, _env_str, check_not_published,
                            expand_path)

from . import glm as _glm
from . import sites as _sites

log = logging.getLogger("vlba.config")

# NWS products that make an antenna's weather BAD while one is in effect over the site.
# ttustatus's two (Tornado / Dust Storm Warning) plus the damaging-wind products (High Wind,
# Extreme Wind, Hurricane, Typhoon, Tropical Storm Warning) and the snowstorm
# products (asked for: Blizzard, Winter Storm, Ice Storm, Snow Squall, Lake Effect Snow
# Warning). Everything else NWS issues is shown, never part of the verdict.
DEFAULT_VETO_EVENTS = (
    "Tornado Warning,Dust Storm Warning,High Wind Warning,Extreme Wind Warning,"
    "Hurricane Warning,Typhoon Warning,Tropical Storm Warning,Blizzard Warning,"
    "Winter Storm Warning,Ice Storm Warning,Snow Squall Warning,Lake Effect Snow Warning")

# GOES-East (GOES-19, 75.2 W) and GOES-West (GOES-18, 137.0 W), the NOAA Open Data buckets
# on AWS. Positions checked 2026-10-08 (NOAA OSPO status page).
DEFAULT_GLM_BUCKETS = "noaa-goes19=-75.2;noaa-goes18=-137.0"

_KNOWN_EVENTS = {k.lower() for k in _alerts.NWS_COLORS} | {k.lower() for k in _alerts.EVENT_COLORS}

# VLBA_VETO_EVENTS values that mean "no warning check". "none" is the one to use: the cron
# wrapper skips empty values in env files (so that an empty line cannot clear an earlier
# file's setting), which makes an empty VLBA_VETO_EVENTS= work under systemd only.
VETO_OFF = ("", "none")

# MRMS's CONUS product, the radar frame inside the contiguous US (vlba.mrms reads its files;
# IEM's lcref pictures show the same data); a CONUS mirror must serve its files.
MRMS_CONUS_PRODUCT = "SeamlessHSR_00.00"
# VLBA_RADAR_COVERAGE_MAX_LAG's upper bound (s): coverage changes over hours, and every hour of
# the lag is one more listing request when the frame's own file is missing.
MAX_COVERAGE_LAG_S = 3600
# WEATHER_ALERTS_MAX_STALE above this is reported on every run (VlbaConfig.doubtful_settings)
DOUBTFUL_ALERTS_MAX_STALE_S = 3 * 3600
_MIRROR_FIELDS = {"Y": r"\d{4}", "m": r"\d{2}", "d": r"\d{2}", "H": r"\d{2}", "M": r"\d{2}", "S": r"\d{2}"}


def mirror_name_regex(name: str):
    """A regex of the file names the strftime pattern ``name`` gives, the time's fields as
    named groups (a field given twice must repeat its value). ValueError for a pattern with
    a field other than %Y %m %d %H %M %S (also "%%" or a last "%"), or whose names do not
    hold the whole time: a listed name must give its file's time."""
    out: List[str] = []
    seen = set()
    pos = 0
    for m in re.finditer(r"%(.?)", name):
        f = m.group(1)
        if f not in _MIRROR_FIELDS:
            raise ValueError("%%%s in the file name (only %%Y %%m %%d %%H %%M %%S are filled in)" % f)
        out.append(re.escape(name[pos:m.start()]))
        out.append("(?P=%s)" % f if f in seen else "(?P<%s>%s)" % (f, _MIRROR_FIELDS[f]))
        seen.add(f)
        pos = m.end()
    out.append(re.escape(name[pos:]))
    if set(_MIRROR_FIELDS) - seen:
        raise ValueError("the file name %r does not hold the whole time (%%Y %%m %%d %%H %%M %%S)" % name)
    return re.compile(r"(?<![\w.-])%s(?![\w.-])" % "".join(out))


def _mirror_pattern(raw) -> str:
    """VLBA_MRMS_CONUS_MIRROR: "none" = no mirror (""; an empty value in an env file counts
    as unset, i.e. the default mirror); else an http(s) URL pattern of a file of
    ``MRMS_CONUS_PRODUCT``, whose name holds the whole time (``mirror_name_regex``) and whose
    directory nothing finer than %H (each hour's directory is listed)."""
    if not isinstance(raw, str):
        raise ValueError("VLBA_MRMS_CONUS_MIRROR must be a URL pattern or none")
    s = raw.strip()
    if s.lower() in VETO_OFF:
        return ""
    if not s.startswith(("http://", "https://")):
        raise ValueError("VLBA_MRMS_CONUS_MIRROR must be an http:// or https:// URL pattern (or none)")
    head, _, name = s.rpartition("/")
    try:
        mirror_name_regex(name)
    except ValueError as e:
        raise ValueError("VLBA_MRMS_CONUS_MIRROR: %s" % e)
    odd = sorted(set(re.findall(r"%(.?)", head)) - set("YmdH"))
    if odd:
        raise ValueError("VLBA_MRMS_CONUS_MIRROR: the directory may hold %%Y %%m %%d %%H only, not %s"
                         % " ".join("%" + f for f in odd))
    if MRMS_CONUS_PRODUCT + "_" not in name:
        raise ValueError("VLBA_MRMS_CONUS_MIRROR: the file name must be MRMS's %s file's" % MRMS_CONUS_PRODUCT)
    return s


def _env_events(name: str, default: str) -> str:
    """VLBA_VETO_EVENTS: unset = ``default``; "none", or set but empty, = "" (no warning
    check); anything else is the comma list as given."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return "" if raw.strip().lower() in VETO_OFF else raw


def _env_flag(name: str, default: bool) -> bool:
    """A VLBA_* switch: 1/0, true/false, yes/no, on/off; unset or empty = ``default``.
    Anything else is a ValueError (the parent's lenient reading would take "n" or
    "disabled" for "on", and a check meant to be off would silently stay on)."""
    v = os.environ.get(name)
    if v is None or not v.strip():
        return default
    s = v.strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    raise ValueError("%s must be 1 or 0 (true/false, yes/no, on/off), not %r" % (name, v))


def parse_event_names(raw: str) -> Tuple[List[str], List[str]]:
    """``"tornado warning, Dust  Storm Warning"`` -> (``["Tornado Warning", "Dust Storm
    Warning"]``, names NWS does not seem to use). Matching is case-insensitive everywhere;
    the names are kept in NWS's Title Case so the page shows them as NWS spells them.
    Duplicates are dropped. A name the colour table does not know is KEPT (NWS renames
    products now and then) and returned in the second list so the generator can warn: a typo
    would otherwise silently never count."""
    out: List[str] = []
    unknown: List[str] = []
    seen = set()
    for part in (raw or "").split(","):
        words = part.split()
        if not words:
            continue
        canon = " ".join(w[:1].upper() + w[1:].lower() for w in words)
        if canon.lower() in seen:
            continue
        seen.add(canon.lower())
        if canon.lower() not in _KNOWN_EVENTS:
            unknown.append(canon)
        out.append(canon)
    return out, unknown


# Values of a switch: a name that is only one of these (or only digits) is a switch written
# into the list (VLBA_VETO_EVENTS=1), never a product.
_SWITCH_WORDS = ("on", "off", "true", "false", "yes", "no", "0", "1")


def check_event_names(raw: str) -> None:
    """ValueError for a VLBA_VETO_EVENTS name that cannot be an NWS product: one holding
    ';' (another separator), '#' (a trailing comment), a quote or a backslash (quoting, or a
    continued line, which the cron wrapper keeps as it is), or consisting only of digits or
    of a switch word. Such a list matches no product, and the warning veto would be off
    without anyone noticing. A name that is merely unknown stays (NWS renames products now
    and then); the generator reports it on every run."""
    for name in parse_event_names(raw)[0]:
        bad = sorted(set(name) & set(";#\"'\\"))
        if bad:
            raise ValueError("VLBA_VETO_EVENTS: %r is not an NWS event name (it holds %s): the names are "
                             "separated by commas, and the value takes no quotes, '#' comments or "
                             "continued lines" % (name, " ".join(bad)))
        if name.isdigit() or name.lower() in _SWITCH_WORDS:
            raise ValueError("VLBA_VETO_EVENTS: %r is not an NWS event name: the value is a comma list of "
                             "warning products such as Tornado Warning (none switches the warning check off)"
                             % name)


def _builtin_site(site: dict):
    """The ``vlba.sites`` entry that ``site`` is (same slug, within 0.05 deg, the rule
    ``VlbaConfig.from_env`` uses to keep a built-in site's code and height), else None."""
    k = {s["slug"]: s for s in _sites.SITES}.get(site.get("slug"))
    try:
        if k is not None and abs(float(site["lat"]) - k["lat"]) < 0.05 and abs(float(site["lon"]) - k["lon"]) < 0.05:
            return k
    except (KeyError, TypeError, ValueError):
        pass
    return None


def check_url_base(url: str, what: str) -> str:
    """``url`` if it is an http(s) base URL with a host name, without white space, query,
    fragment, user name or password (the run appends its own query, and a failed request's
    text, which holds the URL, can reach the page), else ValueError."""
    msg = ("%s must be an http:// or https:// base URL with a host name and without a query, fragment, "
           "user name or password (or none)" % what)
    if not isinstance(url, str) or any(c.isspace() for c in url) or "?" in url or "#" in url:
        raise ValueError(msg)
    try:
        parts = urllib.parse.urlsplit(url)
        parts.port                          # ValueError on a malformed port
    except ValueError:
        raise ValueError(msg)
    if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
        raise ValueError(msg)
    return url


def parse_glm_buckets(raw: str) -> List[Tuple[str, float]]:
    """``"noaa-goes19=-75.2;noaa-goes18=-137.0"`` -> ``[("noaa-goes19", -75.2), ...]``: the
    S3 bucket of each satellite's GLM-L2-LCFA granules and its sub-satellite longitude (east
    positive). ValueError on a malformed entry or a repeated bucket; an empty value gives []
    (no satellite: the GLM layer is then off)."""
    out: List[Tuple[str, float]] = []
    for part in (raw or "").split(";"):
        item = part.strip()
        if not item:
            continue
        name, sep, lon = item.partition("=")
        name = name.strip()
        if not sep or not name or not all(c.isalnum() or c in ".-" for c in name):
            raise ValueError("VLBA_GLM_BUCKETS entry must be bucket=longitude: %r" % item)
        try:
            lonf = float(lon.strip())
        except ValueError:
            raise ValueError("VLBA_GLM_BUCKETS: longitude must be a number: %r" % item)
        if not (-180.0 <= lonf <= 180.0):
            raise ValueError("VLBA_GLM_BUCKETS: longitude out of range: %r" % item)
        if any(name == n for n, _ in out):
            raise ValueError("VLBA_GLM_BUCKETS: bucket %r listed twice" % name)
        out.append((name, lonf))
    return out


@dataclass
class VlbaConfig(Config):
    # ---- the parent's fields with other defaults ---------------------------------------
    sites_source: str = "the built-in list (vlba/sites.py)"
    cache_dir: str = os.path.expanduser("~/.cache/vlbaweather")
    title: str = "VLBA, VLA and GBT weather"
    # The browser reload. The generator runs every 30 min (cron / timer, asked 2026-10-14);
    # reloading every 5 min shows a new run's page within 5 min of its writing.
    refresh_seconds: int = 300
    user_agent: str = "vlbaweather (+https://github.com/kirxkirx/vlbaweather)"
    source_url: str = "https://github.com/kirxkirx/vlbaweather"     # the footer's source-code link
    # A page older than this says so by itself (a banner, the verdicts greyed; vlba/page.py)
    # and status.json carries the limit: two and a half run intervals of 30 min, so one
    # failed or late run raises no alarm and a second one missed does.
    page_stale_min: int = 75                    # VLBA_PAGE_STALE_MIN
    # A run fetches twelve sites, one radar frame per source (more where a ring shows an echo)
    # and ~185 GLM granules (the 30-minute window, 25-30 s, measured 2026-10-14); the first run
    # of a fresh cache also
    # downloads ~16 basemap tiles per site and theme. Measured 2026-10-08 with ten sites and a
    # 5-minute window: a cold run needs about 150 s, a warm one about 40 s. 240 s is well
    # inside the wrapper's 10-minute timeout and the 30-minute run interval.
    run_budget_s: int = 240
    # The runs are 30 min apart (2026-10-14), so the parent's timings meant for runs 2 min
    # apart would expire between two runs: the forecasts' cached copies are re-fetched by
    # every scheduled run (25 min < 30), and the alert feed of the run before is reused for
    # one failed run (40 min): a failed fetch must not drop a warning in effect.
    forecast_ttl: int = 1500
    hourly_ttl: int = 1500
    alerts_max_stale: int = 2400
    # likewise the last good MRMS frame (the map shows it labelled stale; the verdict never
    # counts a frame that old)
    radar_max_stale: int = 2400
    roads_enabled: bool = False     # no road closures (asked)
    lsr_enabled: bool = False
    attribution: str = ("© OpenStreetMap contributors · Radar: NOAA MRMS / NWS · "
                        "Lightning: NOAA GOES GLM · Forecast & alerts: NOAA/NWS")

    # ---- the verdict ---------------------------------------------------------------------
    veto_events: str = DEFAULT_VETO_EVENTS      # VLBA_VETO_EVENTS
    # ttustatus counts a warning from 15 min before its onset; runs 30 min apart need the
    # interval on top, so the page is BAD at least 15 min before every onset (45 min).
    veto_onset_lead_s: int = 2700               # VLBA_VETO_ONSET_LEAD
    radar_km: float = 30.0                      # VLBA_RADAR_KM
    # the weakest echo the maps draw (radar_dbz_min, weather.radar.DBZ_FLOOR): every echo drawn
    # inside the ring counts, snow included, which is often weaker than the 20 dBZ used until
    # 2026-12-24 (ttustatus made the same change that day)
    radar_dbz: float = 5.0                      # VLBA_RADAR_DBZ
    radar_trigger_after: int = 2                # VLBA_RADAR_TRIGGER_AFTER
    radar_hold_s: int = 900                     # VLBA_RADAR_HOLD
    radar_stale_s: int = 1200                   # VLBA_RADAR_STALE
    # The radar frames write "no coverage" like "no echo" (asked 2026-10-12: a radar outage
    # must read "no data", never "clear"): MRMS's own files of the frame tell them apart,
    # or, while NOAA's feed is late, an older one (VLBA_RADAR_COVERAGE_MAX_LAG below).
    radar_coverage: bool = True                 # VLBA_RADAR_COVERAGE
    radar_min_coverage: float = 90.0            # VLBA_RADAR_MIN_COVERAGE (% of the ring)
    # MRMS's files in NOAA's bucket: the radar frames of the contiguous US (IEM's pictures,
    # WEATHER_MRMS_ARCHIVE, while NOAA has no recent file) and the coverage of every ring.
    mrms_url: str = "https://noaa-mrms-pds.s3.amazonaws.com"    # VLBA_MRMS_URL
    # NOAA's feed to the bucket can fall behind: on 2026-11-10 its files came 25-30 min late in
    # every domain, and the radar check read "no data" at every site, while IEM's archive,
    # fed by NCEP directly, had each CONUS file within minutes (as through the bucket's
    # one-hour stall of 2026-09-11; the 94 min of 2026-10-07 reached neither in time).
    mrms_conus_mirror: str = ("https://mtarchive.geol.iastate.edu/%Y/%m/%d/mrms/ncep/SeamlessHSR/"
                              "SeamlessHSR_00.00_%Y%m%d-%H%M%S.grib2.gz")  # VLBA_MRMS_CONUS_MIRROR
    # IEM has no Hawaii or Caribbean files, and MRMS's files can be late everywhere: then a
    # file up to this many seconds before the frame's time stands in, marked stale. A radar
    # that failed after it reads "clear" until a newer file shows it, the exception to the
    # rule above that the user chose on 2026-11-10 (one hour); 0 keeps the rule strict.
    radar_coverage_max_lag_s: int = 3600        # VLBA_RADAR_COVERAGE_MAX_LAG (0..3600)
    nws_cloud_max: float = 60.0                 # VLBA_NWS_CLOUD_MAX (negative = off)
    nws_precip_max: float = 20.0                # VLBA_NWS_PRECIP_MAX (negative = off)
    nws_thunder_max: float = 15.0               # VLBA_NWS_THUNDER_MAX (negative = off)
    nws_winter: bool = True                     # VLBA_NWS_WINTER
    # NWS offices update their gridded forecast a few times a day (measured 2026-10-08: 2 to
    # 6 h between updates): a limit of an hour or two would blank the forecast checks most of
    # the time; an update older than 12 h means the office or the feed has a problem.
    nws_stale_min: int = 720                    # VLBA_NWS_STALE_MIN
    gridpoint_ttl: int = 1500                   # VLBA_GRIDPOINT_TTL (every 30-min run re-fetches)
    gridpoint_max_stale: int = 7200             # VLBA_GRIDPOINT_MAX_STALE
    # Off (asked 2026-10-08): ttustatus's 95 % protects an optical dome from condensation,
    # which does not concern a radio antenna. A value 0..100 switches it back on.
    obs_humidity_max: float = -1.0              # VLBA_OBS_HUMIDITY_MAX (negative = off)
    obs_precip: bool = True                     # VLBA_OBS_PRECIP
    obs_max_km: float = 50.0                    # VLBA_OBS_MAX_KM
    obs_max_delev_m: float = 1000.0             # VLBA_OBS_MAX_DELEV_M
    # NWS's API serves some stations' METARs late (St. Croix's TISX about 40 min, 2026-11-10):
    # when it has no report with weather of the last 90 min, or none of the nearest station's
    # and no rain, the precipitation check reads the stations' METARs from
    # aviationweather.gov's data API; "none" switches that off.
    metar_url: str = "https://aviationweather.gov/api/data/metar"   # VLBA_METAR_URL
    # The VLBA antennas stow in high wind; 45 mph asked for on 2026-10-08 (ttustatus has no
    # wind cut).
    wind_mph: float = 45.0                      # VLBA_WIND_MPH (0 = off)
    state_file: str = ""                        # VLBA_STATE_FILE; default <cache>/vlba_state.json

    # ---- GLM lightning -------------------------------------------------------------------
    glm_enabled: bool = True                    # VLBA_GLM
    glm_km: float = 50.0                        # VLBA_GLM_KM
    glm_hold_s: int = 1800                      # VLBA_GLM_HOLD
    # The run interval (30 min since 2026-10-14): the window plus its minute of overlap covers
    # the 30-minute hold above, so no flash that could still count goes unexamined; a flash of
    # the window older than the hold no longer counts.
    glm_window_min: int = 30                    # VLBA_GLM_WINDOW_MIN
    glm_stride: int = 1                         # VLBA_GLM_STRIDE
    glm_buckets: str = DEFAULT_GLM_BUCKETS      # VLBA_GLM_BUCKETS
    # GLM's field of view ends about 62 deg of arc from the sub-satellite point diagonally
    # (measured 2026-10-14 in the granules: GOES-18 sees nothing at the GBT, 64.9 deg away)
    glm_max_arc_deg: float = 62.0               # VLBA_GLM_MAX_ARC
    glm_timeout_s: int = 90                     # VLBA_GLM_TIMEOUT (184 granules: ~25 s measured)
    glm_workers: int = 4                        # VLBA_GLM_WORKERS
    # A satellite's window is complete only when its newest granule ends at most this long
    # before the run: granules are published 5-75 s after their end (measured 2026-11-12),
    # so the newest one listed ends 10-95 s before the run on a healthy feed.
    glm_max_lag_s: int = 300                    # VLBA_GLM_MAX_LAG

    # ---- radar for sites outside the MRMS grid ------------------------------------------
    island_radar: bool = True                   # VLBA_ISLAND_RADAR
    nwsradar_url: str = "https://opengeo.ncep.noaa.gov/geoserver"   # VLBA_NWSRADAR_URL
    nwsradar_max_stale: int = 2400              # VLBA_NWSRADAR_MAX_STALE (one failed 30-min run)

    @classmethod
    def from_env(cls, **overrides) -> "VlbaConfig":
        """Defaults <- WEATHER_* and VLBA_* environment <- keyword overrides, then validation.
        The VLBA site list is used unless ``--sites`` (the ``sites`` override), ``WEATHER_SITES``
        or ``WEATHER_SITES_FILE`` names other sites."""
        builtin = (overrides.get("sites") is None and not _env_str("WEATHER_SITES", "")
                   and not _env_str("WEATHER_SITES_FILE", ""))
        if builtin:
            overrides = dict(overrides, sites=[dict(s) for s in _sites.SITES])
        c = super().from_env(**overrides)
        if builtin:
            c.sites_source = "the built-in list (vlba/sites.py)"
            c._site_where = {s["slug"]: "vlba/sites.py entry %d" % n
                             for n, s in enumerate(c.sites, 1)}
        else:
            # a built-in site named through --sites / WEATHER_SITES keeps its code and height
            # (the parent's format has neither; the station elevation rule needs the height)
            known = {s["slug"]: s for s in _sites.SITES}
            for s in c.sites:
                k = known.get(s.get("slug"))
                try:
                    near = k is not None and abs(float(s["lat"]) - k["lat"]) < 0.05 \
                        and abs(float(s["lon"]) - k["lon"]) < 0.05
                except (KeyError, TypeError, ValueError):
                    near = False
                if near:
                    s.setdefault("code", k["code"])
                    s.setdefault("elev_m", k["elev_m"])
        # the parent's switches that this page uses, read strictly (the parent's reading takes
        # "n" or "disabled" for "on")
        c.show_sun = _env_flag("WEATHER_SHOW_SUN", c.show_sun)
        c.tile_dark_invert = _env_flag("WEATHER_TILE_DARK_INVERT", c.tile_dark_invert)
        c.radar_enabled = _env_flag("WEATHER_RADAR", c.radar_enabled)
        c.verbose = _env_flag("WEATHER_VERBOSE", c.verbose)
        # road closures and storm reports are not part of this page (make_vlba_page never
        # loads them): a request for them is said to be ignored, never silently dropped
        roads_asked = [n for n in ("WEATHER_ROADS", "WEATHER_LSR") if _env_bool(n, False)]
        c.veto_events = _env_events("VLBA_VETO_EVENTS", c.veto_events)    # "none": no warning check
        c.veto_onset_lead_s = _env_int("VLBA_VETO_ONSET_LEAD", c.veto_onset_lead_s)
        c.radar_km = _env_float("VLBA_RADAR_KM", c.radar_km)
        c.radar_dbz = _env_float("VLBA_RADAR_DBZ", c.radar_dbz)
        c.radar_trigger_after = _env_int("VLBA_RADAR_TRIGGER_AFTER", c.radar_trigger_after)
        c.radar_hold_s = _env_int("VLBA_RADAR_HOLD", c.radar_hold_s)
        c.radar_stale_s = _env_int("VLBA_RADAR_STALE", c.radar_stale_s)
        c.radar_coverage = _env_flag("VLBA_RADAR_COVERAGE", c.radar_coverage)
        c.radar_min_coverage = _env_float("VLBA_RADAR_MIN_COVERAGE", c.radar_min_coverage)
        c.mrms_url = _env_str("VLBA_MRMS_URL", c.mrms_url)
        c.mrms_conus_mirror = _env_str("VLBA_MRMS_CONUS_MIRROR", c.mrms_conus_mirror)
        c.radar_coverage_max_lag_s = _env_int("VLBA_RADAR_COVERAGE_MAX_LAG", c.radar_coverage_max_lag_s)
        c.nws_cloud_max = _env_float("VLBA_NWS_CLOUD_MAX", c.nws_cloud_max)
        c.nws_precip_max = _env_float("VLBA_NWS_PRECIP_MAX", c.nws_precip_max)
        c.nws_thunder_max = _env_float("VLBA_NWS_THUNDER_MAX", c.nws_thunder_max)
        c.nws_winter = _env_flag("VLBA_NWS_WINTER", c.nws_winter)
        c.nws_stale_min = _env_int("VLBA_NWS_STALE_MIN", c.nws_stale_min)
        c.page_stale_min = _env_int("VLBA_PAGE_STALE_MIN", c.page_stale_min)
        c.gridpoint_ttl = _env_int("VLBA_GRIDPOINT_TTL", c.gridpoint_ttl)
        c.gridpoint_max_stale = _env_int("VLBA_GRIDPOINT_MAX_STALE", c.gridpoint_max_stale)
        c.obs_humidity_max = _env_float("VLBA_OBS_HUMIDITY_MAX", c.obs_humidity_max)
        c.obs_precip = _env_flag("VLBA_OBS_PRECIP", c.obs_precip)
        c.obs_max_km = _env_float("VLBA_OBS_MAX_KM", c.obs_max_km)
        c.obs_max_delev_m = _env_float("VLBA_OBS_MAX_DELEV_M", c.obs_max_delev_m)
        c.metar_url = _env_str("VLBA_METAR_URL", c.metar_url)
        c.wind_mph = _env_float("VLBA_WIND_MPH", c.wind_mph)
        c.state_file = _env_str("VLBA_STATE_FILE", c.state_file)
        c.glm_enabled = _env_flag("VLBA_GLM", c.glm_enabled)
        c.glm_km = _env_float("VLBA_GLM_KM", c.glm_km)
        c.glm_hold_s = _env_int("VLBA_GLM_HOLD", c.glm_hold_s)
        c.glm_window_min = _env_int("VLBA_GLM_WINDOW_MIN", c.glm_window_min)
        c.glm_stride = _env_int("VLBA_GLM_STRIDE", c.glm_stride)
        c.glm_buckets = _env_str("VLBA_GLM_BUCKETS", c.glm_buckets)
        c.glm_max_arc_deg = _env_float("VLBA_GLM_MAX_ARC", c.glm_max_arc_deg)
        c.glm_timeout_s = _env_int("VLBA_GLM_TIMEOUT", c.glm_timeout_s)
        c.glm_workers = _env_int("VLBA_GLM_WORKERS", c.glm_workers)
        c.glm_max_lag_s = _env_int("VLBA_GLM_MAX_LAG", c.glm_max_lag_s)
        c.island_radar = _env_flag("VLBA_ISLAND_RADAR", c.island_radar)
        c.nwsradar_url = _env_str("VLBA_NWSRADAR_URL", c.nwsradar_url)
        c.nwsradar_max_stale = _env_int("VLBA_NWSRADAR_MAX_STALE", c.nwsradar_max_stale)
        for k, v in overrides.items():          # keyword overrides win over the environment
            if v is None or k == "sites":
                continue
            if k not in {f.name for f in fields(cls)}:
                raise TypeError("unknown config override %r" % k)
            setattr(c, k, v)
        c.roads_enabled = c.lsr_enabled = False
        if roads_asked:
            log.warning("%s: road closures and storm reports are not part of this page; ignored",
                        " and ".join(roads_asked))
        c.validate_vlba()
        return c

    def _validate_roads(self) -> None:
        """The road layers are not part of this page (``from_env`` switches them off), so
        their settings, which vlbaweather.env.example calls unused, are not checked: a value
        left over from local-weather-awareness must not stop the page."""

    def validate_vlba(self) -> None:
        """The VLBA_* values (the parent's ``validate`` has already run)."""
        def positive(name: str, value, what: str) -> None:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
                    or not value > 0:
                raise ValueError("%s must be a positive number%s" % (name, what))

        check_event_names(self.veto_events)
        # the seconds settings end at 7 days (MAX_AGE_S): far above any sensible value, and far
        # below the overflow of a date minus a huge lead in the middle of a run
        if isinstance(self.veto_onset_lead_s, bool) or not isinstance(self.veto_onset_lead_s, int) \
                or not (0 <= self.veto_onset_lead_s <= MAX_AGE_S):
            raise ValueError("VLBA_VETO_ONSET_LEAD must be a whole number of seconds, 0..%d (7 days)" % MAX_AGE_S)
        positive("VLBA_RADAR_KM", self.radar_km, " (km)")
        if self.radar_km > 300:
            raise ValueError("VLBA_RADAR_KM must be <= 300 (km)")
        if self.island_radar and self.radar_km > self.map_km / 2.0:
            # the NWS composites are fetched for the map frame only: a wider ring is partly unseen
            raise ValueError("VLBA_RADAR_KM must be <= %.0f km, half the map width (WEATHER_MAP_MILES), while "
                             "VLBA_ISLAND_RADAR=1: the island composites cover the map only" % (self.map_km / 2.0))
        if not isinstance(self.radar_dbz, (int, float)) or isinstance(self.radar_dbz, bool) \
                or not (-30 <= self.radar_dbz <= 80):
            raise ValueError("VLBA_RADAR_DBZ must be a reflectivity between -30 and 80 (dBZ)")
        # each run fetches the frames before the newest one that a confirmation needs
        # (make_vlba_page._earlier_mrms and _earlier_island_checks): more per extra frame, so the
        # count is bounded
        if isinstance(self.radar_trigger_after, bool) or not isinstance(self.radar_trigger_after, int) \
                or not (1 <= self.radar_trigger_after <= 6):
            raise ValueError("VLBA_RADAR_TRIGGER_AFTER must be a whole number, 1..6")
        if isinstance(self.radar_min_coverage, bool) or not isinstance(self.radar_min_coverage, (int, float)) \
                or not math.isfinite(self.radar_min_coverage) or not (0 <= self.radar_min_coverage <= 100):
            raise ValueError("VLBA_RADAR_MIN_COVERAGE must be a percentage, 0..100")
        if not isinstance(self.mrms_url, str) or not self.mrms_url.startswith(("http://", "https://")):
            raise ValueError("VLBA_MRMS_URL must be an http:// or https:// URL")
        self.mrms_url = self.mrms_url.rstrip("/")
        self.mrms_conus_mirror = _mirror_pattern(self.mrms_conus_mirror)
        if isinstance(self.radar_coverage_max_lag_s, bool) or not isinstance(self.radar_coverage_max_lag_s, int) \
                or not (0 <= self.radar_coverage_max_lag_s <= MAX_COVERAGE_LAG_S):
            raise ValueError("VLBA_RADAR_COVERAGE_MAX_LAG must be a whole number of seconds, 0..%d"
                             % MAX_COVERAGE_LAG_S)
        if not isinstance(self.glm_hold_s, bool) and isinstance(self.glm_hold_s, int) and 0 <= self.glm_hold_s < 60:
            # a flash counts only while it is younger than the hold: a shorter one ignores flashes
            raise ValueError("VLBA_GLM_HOLD must be >= 60 s (a shorter hold would ignore the flashes; "
                             "VLBA_GLM=0 switches lightning off)")
        for name, value in (("VLBA_RADAR_HOLD", self.radar_hold_s),
                            ("VLBA_RADAR_STALE", self.radar_stale_s),
                            ("VLBA_GLM_HOLD", self.glm_hold_s),
                            ("VLBA_GRIDPOINT_TTL", self.gridpoint_ttl),
                            ("VLBA_GRIDPOINT_MAX_STALE", self.gridpoint_max_stale),
                            ("VLBA_NWSRADAR_MAX_STALE", self.nwsradar_max_stale)):
            if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= MAX_AGE_S):
                raise ValueError("%s must be a whole number of seconds, 0..%d (7 days)" % (name, MAX_AGE_S))
        # an echo is confirmed by the scans before the newest frame, looked for up to
        # VLBA_RADAR_STALE before it, and two frames further apart than that are not consecutive:
        # the span must hold one scan per extra frame at the slowest cadence (a radar completes a
        # volume scan every 4.5-10 min: 600 s each) plus 360 s for the frames' 2-minute grid and two
        # frames missing from the archive. A shorter one could never confirm an echo: rain would
        # read "unconfirmed" or "no data", never BAD
        need_s = 360 + 600 * (self.radar_trigger_after - 1)
        if self.radar_stale_s < need_s:
            raise ValueError("VLBA_RADAR_STALE=%d is too short for VLBA_RADAR_TRIGGER_AFTER=%d: VLBA_RADAR_STALE "
                             "must be >= %d (360 s, plus 600 s for every frame after the first: a radar completes "
                             "a scan only every 4.5-10 min), or an echo could never be confirmed"
                             % (self.radar_stale_s, self.radar_trigger_after, need_s))
        for name, value in (("VLBA_NWS_CLOUD_MAX", self.nws_cloud_max),
                            ("VLBA_NWS_PRECIP_MAX", self.nws_precip_max),
                            ("VLBA_NWS_THUNDER_MAX", self.nws_thunder_max),
                            ("VLBA_OBS_HUMIDITY_MAX", self.obs_humidity_max)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
                    or value > 100:
                raise ValueError("%s must be a percentage (<= 100; negative switches the check off)"
                                 % name)
        if isinstance(self.nws_stale_min, bool) or not isinstance(self.nws_stale_min, int) \
                or not (1 <= self.nws_stale_min <= MAX_AGE_S // 60):
            raise ValueError("VLBA_NWS_STALE_MIN must be a whole number of minutes, 1..%d (7 days)"
                             % (MAX_AGE_S // 60))
        positive("VLBA_OBS_MAX_KM", self.obs_max_km, " (km)")
        positive("VLBA_OBS_MAX_DELEV_M", self.obs_max_delev_m, " (m)")
        if isinstance(self.wind_mph, bool) or not isinstance(self.wind_mph, (int, float)) \
                or not math.isfinite(self.wind_mph) or self.wind_mph < 0:
            raise ValueError("VLBA_WIND_MPH must be a speed >= 0 (0 = no wind check)")
        positive("VLBA_GLM_KM", self.glm_km, " (km)")
        if self.glm_km > 500:
            raise ValueError("VLBA_GLM_KM must be <= 500 (km)")
        if isinstance(self.glm_window_min, bool) or not isinstance(self.glm_window_min, int) \
                or not (1 <= self.glm_window_min <= 60):
            raise ValueError("VLBA_GLM_WINDOW_MIN must be a whole number of minutes, 1..60")
        if isinstance(self.glm_stride, bool) or not isinstance(self.glm_stride, int) \
                or not (1 <= self.glm_stride <= 30):
            raise ValueError("VLBA_GLM_STRIDE must be a whole number, 1..30")
        parse_glm_buckets(self.glm_buckets)
        if not isinstance(self.glm_max_arc_deg, (int, float)) or isinstance(self.glm_max_arc_deg, bool) \
                or not (0 < self.glm_max_arc_deg <= 90):
            raise ValueError("VLBA_GLM_MAX_ARC must be between 0 and 90 (degrees of arc)")
        self._check_glm_coverage()
        # the fetch also stops with the run budget (WEATHER_RUN_BUDGET, at most an hour)
        if isinstance(self.glm_timeout_s, bool) or not isinstance(self.glm_timeout_s, int) \
                or not (5 <= self.glm_timeout_s <= 3600):
            raise ValueError("VLBA_GLM_TIMEOUT must be a whole number of seconds, 5..3600")
        if isinstance(self.glm_workers, bool) or not isinstance(self.glm_workers, int) \
                or not (1 <= self.glm_workers <= 16):
            raise ValueError("VLBA_GLM_WORKERS must be a whole number, 1..16")
        if isinstance(self.glm_max_lag_s, bool) or not isinstance(self.glm_max_lag_s, int) \
                or not (60 <= self.glm_max_lag_s <= 1800):
            raise ValueError("VLBA_GLM_MAX_LAG must be a whole number of seconds, 60..1800")
        if not isinstance(self.nwsradar_url, str) or not self.nwsradar_url.startswith(("http://", "https://")):
            raise ValueError("VLBA_NWSRADAR_URL must be an http:// or https:// URL")
        self.nwsradar_url = self.nwsradar_url.rstrip("/")
        if not isinstance(self.metar_url, str):
            raise ValueError("VLBA_METAR_URL must be an http:// or https:// URL, or none")
        self.metar_url = "" if self.metar_url.strip().lower() in VETO_OFF else self.metar_url.strip().rstrip("/")
        if self.metar_url:
            check_url_base(self.metar_url, "VLBA_METAR_URL")
        if isinstance(self.page_stale_min, bool) or not isinstance(self.page_stale_min, int) \
                or not (10 <= self.page_stale_min <= 1440):
            raise ValueError("VLBA_PAGE_STALE_MIN must be a whole number of minutes, 10..1440")
        # from_env applies the keyword overrides (out_dir, cache_dir) again after the parent's
        # validate(): expand and compare the paths once more, as for the environment's values
        self._check_paths()
        if not self.state_file:
            self.state_file = os.path.join(self.cache_dir, "vlba_state.json")
        # "~/..." like WEATHER_CACHE_DIR; a relative path would land in the cron job's cwd
        self.state_file = expand_path(self.state_file, "VLBA_STATE_FILE")
        check_not_published("VLBA_STATE_FILE", self.state_file, self.out_dir)

    def _check_glm_coverage(self) -> None:
        """With GLM on, every built-in site (``vlba.sites``) among the configured ones must be
        covered by a configured satellite (``vlba.glm.site_in_fov``, the rule the lightning
        layer applies). An uncovered site's lightning check reads "off", which is not missing
        data: a longitude without its minus sign or a small VLBA_GLM_MAX_ARC would switch
        lightning off at those antennas with no error. Other sites (WEATHER_SITES, --sites)
        may lie outside every satellite's view: their check is "off", as documented."""
        if not self.glm_enabled:
            return
        sats = parse_glm_buckets(self.glm_buckets)
        lost = []
        for s in self.sites:
            if _builtin_site(s) is not None and not any(
                    _glm.site_in_fov(s["lat"], s["lon"], lon, self.glm_max_arc_deg) for _, lon in sats):
                lost.append("%s (%s)" % (s["slug"], s.get("name") or s["slug"]))
        if lost:
            raise ValueError("VLBA_GLM_BUCKETS / VLBA_GLM_MAX_ARC: no configured satellite covers %s, so "
                             "lightning would be off there; the longitudes are east positive (GOES-East "
                             "-75.2, GOES-West -137.0) and GLM sees about 62 degrees of arc from the "
                             "sub-satellite point. VLBA_GLM=0 switches lightning off" % ", ".join(lost))

    def doubtful_settings(self) -> List[str]:
        """Values that are legal but look wrong for a verdict, one text each (the generator
        logs a WARNING and records a run error for each on every run). A last good alert feed
        reused for more than 3 h (six failed 30-minute runs; the default is 40 min) answers
        "no warning in effect" for warnings NWS has issued since, and a tornado warning
        typically lasts 30 to 60 min."""
        out = []
        if self.check_enabled("warning") and self.alerts_max_stale > DOUBTFUL_ALERTS_MAX_STALE_S:
            out.append("WEATHER_ALERTS_MAX_STALE=%d: an alert feed up to %.1f h old can answer \"no warning in "
                       "effect\" (more than %d h looks like a typo; the default is 2400 s)"
                       % (self.alerts_max_stale, self.alerts_max_stale / 3600.0, DOUBTFUL_ALERTS_MAX_STALE_S // 3600))
        return out

    def insecure_sources(self) -> List[str]:
        """The settings whose plain http:// URL feeds a verdict check that is on: the radar
        frames and coverage, the island composites, the METARs. Without TLS anyone on the path
        can answer "no echo" or "no precipitation"; the generator warns and records a run
        error for each on every run (http:// stays allowed for a local mirror)."""
        radar = bool(self.radar_enabled)
        coverage = bool(self.radar_coverage) and bool(self.island_radar)      # the islands' files
        out = []
        for name, url, used in (("WEATHER_MRMS_ARCHIVE", self.mrms_archive, radar),
                                ("VLBA_MRMS_URL", self.mrms_url, radar or coverage),
                                ("VLBA_MRMS_CONUS_MIRROR", self.mrms_conus_mirror, radar),
                                ("VLBA_NWSRADAR_URL", self.nwsradar_url, self.island_radar),
                                ("VLBA_METAR_URL", self.metar_url, self.obs_precip)):
            if used and isinstance(url, str) and url.strip().lower().startswith("http://"):
                out.append(name)
        return out

    # ---- derived -----------------------------------------------------------------------
    @property
    def veto_event_names(self) -> List[str]:
        """The warning products that count, in NWS Title Case (``parse_event_names``)."""
        return parse_event_names(self.veto_events)[0]

    @property
    def glm_satellites(self) -> List[Tuple[str, float]]:
        """``[(bucket, sub-satellite longitude), ...]`` (``parse_glm_buckets``)."""
        return parse_glm_buckets(self.glm_buckets)

    def check_enabled(self, key: str) -> bool:
        """Whether a verdict check is switched on in this configuration (``decision`` keys:
        warning, radar, glm, forecast_cloud, forecast_precip, forecast_thunder,
        forecast_winter, obs_precip, obs_humidity, wind)."""
        return {
            "warning": bool(self.veto_event_names),
            "radar": bool(self.radar_enabled or self.island_radar),
            "glm": bool(self.glm_enabled and self.glm_satellites),
            "forecast_cloud": self.nws_cloud_max >= 0,
            "forecast_precip": self.nws_precip_max >= 0,
            "forecast_thunder": self.nws_thunder_max >= 0,
            "forecast_winter": bool(self.nws_winter),
            "obs_precip": bool(self.obs_precip),
            "obs_humidity": self.obs_humidity_max >= 0,
            "wind": self.wind_mph > 0,
        }.get(key, False)
