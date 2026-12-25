#!/bin/bash
# Install vlbaweather (the VLBA antenna weather page) as a cron job, for hosts without
# systemd such as Gentoo with OpenRC. Every 30 minutes cron runs
# deploy/vlbaweather-cron.sh as an unprivileged user; it regenerates the static page into
# OUT_DIR, which Apache serves as https://<host>/vlbaweather/. (On a systemd host
# deploy/install.sh does the same with a service + timer; use one or the other, not both.)
#
# vlbaweather is a checkout of its own (https://github.com/kirxkirx/vlbaweather; the weather
# package it is built on is copied in) and installs beside local-weather-awareness's cron job
# when a host runs both: its own env files, cron line, output and cache directories.
#
# Usage:  sudo RUN_USER=weather ./deploy/install-cron.sh [OUT_DIR] [RUN_USER]   (in the checkout)
#   OUT_DIR   where index.html + PNGs go. Default: WEATHER_OUT_DIR from
#             /etc/vlbaweather.env or ~RUN_USER/vlbaweather.env, else
#             /var/www/localhost/htdocs/vlbaweather when /var/www/localhost/htdocs exists
#             (Gentoo's default DocumentRoot), else /var/www/html/vlbaweather.
#   CACHE_DIR (environment only) the generator's cache. Default: WEATHER_CACHE_DIR from those
#             env files, else ~RUN_USER/.cache/vlbaweather.
#   RUN_USER  account that runs the job (default: the sudo caller, else the owner of this
#             checkout; root is refused).
#   DRY_RUN=1 print what would be done and change nothing (no root needed, unless only root
#             may read an env file). The files it would write (env file, crontab, Apache
#             snippet) go to a temp dir for review.
#
# Steps (idempotent: rerun it after an update that touched deploy/):
#   1. resolve the user and the paths; an OUT_DIR / CACHE_DIR that contradicts an env file
#      is refused (the wrapper loads the env files at run time, so they would win), and so is
#      one taken from an env file the run user can write (~RUN_USER/vlbaweather.env): this
#      script runs as root and hands those directories to RUN_USER;
#   2. create the output and cache directories, owned by RUN_USER (see prepare_dir: root
#      never acts on a path the run user controls, and never takes over a system directory
#      or an existing directory of someone else);
#   3. make /etc/vlbaweather.env set WEATHER_OUT_DIR and WEATHER_CACHE_DIR: the resolved
#      values are appended when missing, no other line is ever rewritten; a new file is
#      0640 root:RUN_GROUP (the cron job reads it as RUN_USER), an existing one keeps its
#      mode (a note when every account can read it, a warning when RUN_USER cannot);
#   4. put "*/30 * * * * <checkout>/deploy/vlbaweather-cron.sh # vlbaweather"
#      into RUN_USER's crontab, replacing an older vlbaweather line and keeping every other
#      line (local-weather-awareness's "# local-weather-awareness" line included);
#   5. check that a cron daemon is running (prints the Gentoo fix when none is);
#   6. render the Apache snippet with the real OUT_DIR to
#      /etc/vlbaweather/apache-vlbaweather.conf;
#   7. run the generator once as RUN_USER through the wrapper (a failure is not fatal);
#   8. print the next steps: Apache, checks, uninstall.
# It never edits the Apache configuration itself.
#
# Test hooks (environment): ENV_FILES (env files to read, space-separated; default
# "/etc/vlbaweather.env ~RUN_USER/vlbaweather.env"), SYSTEM_ENV_FILE (the file step 3
# completes; default /etc/vlbaweather.env), GENTOO_DOCROOT (default
# /var/www/localhost/htdocs), ETC_DIR (default /etc/vlbaweather).
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"                 # the vlbaweather checkout
WRAPPER="$REPO/deploy/vlbaweather-cron.sh"
DRY_RUN="${DRY_RUN:-}"
ETC_DIR="${ETC_DIR:-/etc/vlbaweather}"                    # rendered Apache snippet lives here
SYSTEM_ENV_FILE="${SYSTEM_ENV_FILE:-/etc/vlbaweather.env}"
GENTOO_DOCROOT="${GENTOO_DOCROOT:-/var/www/localhost/htdocs}"
REQ_OUT_DIR="${1:-${OUT_DIR:-}}"                           # asked for explicitly (argument or env)
REQ_CACHE_DIR="${CACHE_DIR:-}"
CRON_TAG="# vlbaweather"
GENTOO_CRON_FIX="emerge --ask sys-process/cronie && rc-update add cronie default && rc-service cronie start"

die() { echo "error: $*" >&2; exit 1; }
run() {  # run CMD...: execute, or just print it in dry-run mode
    if [ -n "$DRY_RUN" ]; then echo "+ $*"; else "$@"; fi
}
printable() {  # printable TEXT: TEXT without control bytes, for printing a value read from an
               # env file or a link (an escape sequence could hide or forge the lines around it)
    printf '%s' "$1" | LC_ALL=C tr -d '\000-\037\177'
}

# The generator imports its copy of the weather package from the checkout itself.
[ -f "$REPO/weather/__init__.py" ] \
    || die "$REPO/weather/__init__.py not found: an incomplete vlbaweather checkout (the
       generator imports the weather package from it). Clone the whole repository and run
       <checkout>/deploy/install-cron.sh from there."

if [ -z "$DRY_RUN" ] && [ "$(id -u)" -ne 0 ]; then
    die "run me as root:  sudo RUN_USER=<user> $0 [OUT_DIR]   (or DRY_RUN=1 $0 to preview)"
fi
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
PREVIEW=""
if [ -n "$DRY_RUN" ]; then
    PREVIEW="$(mktemp -d)"
    ETC_DIR="$PREVIEW/vlbaweather"
    echo "DRY RUN: nothing is changed; preview files go to $PREVIEW"
fi

# ---- 1. who runs it --------------------------------------------------------------------
RUN_USER="${2:-${RUN_USER:-${SUDO_USER:-$(stat -c %U "$REPO")}}}"
[ "$RUN_USER" != "root" ] || die "refusing to run the generator as root; pass RUN_USER=<user>" \
    "(e.g. create one: useradd --system --create-home --shell /sbin/nologin weather)"
id "$RUN_USER" >/dev/null 2>&1 || die "no such user: $RUN_USER" \
    "(create it: useradd --system --create-home --shell /sbin/nologin $RUN_USER)"
RUN_GROUP="$(id -gn "$RUN_USER")"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
[ -n "$RUN_HOME" ] || die "cannot determine the home directory of $RUN_USER"
# Root runs this script and installs files from the checkout, so whoever can change the
# checkout chooses what root runs at the next rerun. A warning only (a check inside a script
# that the same account can edit proves nothing), but it names the risk and the fix.
checkout_writers() {  # prints the checkout paths the run user or others could change
    local admin p owner mode
    admin="${SUDO_USER:-$(id -un)}"
    for p in "$REPO" "$REPO/deploy" "$REPO"/deploy/*; do
        [ -e "$p" ] || continue
        owner="$(stat -L -c %U -- "$p" 2>/dev/null)" || continue
        mode="$(stat -L -c %a -- "$p" 2>/dev/null)" || continue
        if { [ "$owner" = "$RUN_USER" ] && [ "$owner" != "$admin" ]; } \
                || [ $((0$mode & 022)) -ne 0 ]; then
            # printable: a file name the run user chose must not erase this warning
            printf '           %s (owner %s, mode %s)\n' "$(printable "$p")" "$owner" "$mode"
        fi
    done
}
WRITERS="$(checkout_writers)"
if [ -n "$WRITERS" ]; then
    cat >&2 <<MSG
WARNING: root runs this installer and installs files from the checkout, but $RUN_USER (the
         account that runs the generator) or other accounts can change these:
$WRITERS
         Code running as $RUN_USER could then make the next installer run do anything as
         root. Let root or your own admin account own the checkout, writable by nobody
         else: chown -R root:root '$REPO' && chmod -R go-w '$REPO'
MSG
fi

# ---- 1. paths: argument / environment, else the env files, else the default ---------------
# The files the cron wrapper loads before every run, in its order (later wins).
ENV_FILES="${ENV_FILES:-$SYSTEM_ENV_FILE $RUN_HOME/vlbaweather.env}"
# A preview without root may be unable to read them: it would then show the default paths as if
# nothing else were set.
for f in $ENV_FILES; do
    [ ! -e "$f" ] || [ -r "$f" ] || die "cannot read $f as $(id -un), and it may set the paths.
       Run the preview as root: sudo DRY_RUN=1 RUN_USER=$RUN_USER $0"
done
# The wrapper refuses an env file that is not owned by root or RUN_USER, or that it, what it
# links to, or their directories are writable by group or others (a home file written with
# umask 002, say), and then does not run the generator. That is one line in the cron log: say
# so here. wrapper_refuses FILE: the wrapper's rule (env_file_trusted), seen as RUN_USER.
wrapper_refuses() {
    local f="$1" t p uid mode run_uid
    run_uid="$(id -u "$RUN_USER")"
    t="$(readlink -f -- "$f" 2>/dev/null)" || t=""
    [ -n "$t" ] || t="$f"
    for p in "$f" "$(dirname -- "$f")" "$t" "$(dirname -- "$t")"; do
        uid="$(stat -L -c %u -- "$p" 2>/dev/null)" || return 0
        mode="$(stat -L -c %a -- "$p" 2>/dev/null)" || return 0
        { [ "$uid" = 0 ] || [ "$uid" = "$run_uid" ]; } || return 0
        [ $((0$mode & 022)) -eq 0 ] || return 0
    done
    return 1
}
for envf in $ENV_FILES; do
    if [ -f "$envf" ] && wrapper_refuses "$envf"; then
        echo "WARNING: the cron wrapper refuses the env file $(printable "$envf") (owner" \
             "$(stat -L -c %U -- "$envf" 2>/dev/null || echo ?), mode $(stat -L -c %a -- "$envf" 2>/dev/null || echo ?)):" \
             "it, what it links to, or its directory is not owned by root or $RUN_USER, or is" \
             "writable by group or others, and does not run the generator without it. Fix the" \
             "owner or mode (e.g. chmod go-w '$(printable "$envf")') and rerun." >&2
    fi
done
# env_value, env_lookup, env_source and canon are the same as in deploy/install.sh (a test
# keeps them identical); they read the env files the way the wrapper parses them.
env_value() {  # env_value FILE KEY: the last non-empty KEY=value of FILE, read the way the cron
               # wrapper reads it (blanks around '=' and the value, a CR and one pair of
               # surrounding quotes removed; KEY="" sets nothing)
    [ -r "$1" ] || return 0
    sed -n -e 's/\r$//' -e "s/^[[:space:]]*$2[[:space:]]*=[[:space:]]*//p" "$1" \
        | sed -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/" -e '/^$/d' \
        | tail -n 1
}
env_lookup() {  # env_lookup KEY: its value across the env files (the last file that sets it wins)
    local val="" f v
    for f in $ENV_FILES; do
        v="$(env_value "$f" "$1")"
        [ -z "$v" ] || val="$v"
    done
    printf '%s' "$val"
}
env_source() {  # env_source KEY: the env file whose KEY= is the one env_lookup returns
    local src="" f
    for f in $ENV_FILES; do
        [ -z "$(env_value "$f" "$1")" ] || src="$f"
    done
    printf '%s' "$src"
}
file_trusted() {  # file_trusted FILE: owned by root or by whoever runs this script, and neither
                  # it nor its directory writable by anybody else (so ~RUN_USER/vlbaweather.env
                  # is NOT trusted when root runs the installer for RUN_USER)
    local f="$1" me d uid mode
    me="$(id -u)"
    for d in "$f" "$(dirname "$f")"; do
        uid="$(stat -L -c %u "$d" 2>/dev/null)" || return 1
        mode="$(stat -L -c %a "$d" 2>/dev/null)" || return 1
        [ "$uid" = 0 ] || [ "$uid" = "$me" ] || return 1
        [ $((0$mode & 022)) -eq 0 ] || return 1          # group- or other-writable
    done
    return 0
}
path_from_trusted_file() {  # path_from_trusted_file KEY: stop when the env file that sets KEY
                            # could be changed by somebody other than the user running this
    local key="$1" src
    src="$(env_source "$key")"
    [ -n "$src" ] || return 0
    file_trusted "$src" && return 0
    die "$src sets $key, but that file or its directory belongs to another user or is
       writable by others (file: owner $(stat -L -c %U "$src" 2>/dev/null || echo ?), mode
       $(stat -L -c %a "$src" 2>/dev/null || echo ?)). This installer runs as $(id -un), creates
       that directory and hands it to $RUN_USER, so it takes the path only from a file nobody
       else can change. Move the $key line to $SYSTEM_ENV_FILE (owned by root, mode 0640,
       group $RUN_GROUP) and rerun."
}
canon() {  # canon PATH: a leading ~ or ~RUN_USER becomes RUN_USER's home, as config.py reads it at
           # run time (another account's ~name stays, and is refused below as not absolute); no
           # trailing slash, // and /./ collapsed; symlinks are NOT resolved
    local p="$1"
    # shellcheck disable=SC2088  # the quoted ~ is the literal text being matched
    case "$p" in
        "~" | "~/"*) p="$RUN_HOME${p#\~}" ;;
        "~$RUN_USER" | "~$RUN_USER/"*) p="$RUN_HOME${p#"~$RUN_USER"}" ;;
    esac
    case "$p" in
        /*) realpath -m -s -- "$p" 2>/dev/null || printf '%s' "${p%/}" ;;
        *)  printf '%s' "${p%/}" ;;
    esac
}
path_from_trusted_file WEATHER_OUT_DIR
path_from_trusted_file WEATHER_CACHE_DIR
ENV_OUT_DIR="$(env_lookup WEATHER_OUT_DIR)"
ENV_CACHE_DIR="$(env_lookup WEATHER_CACHE_DIR)"
[ -z "$ENV_OUT_DIR" ] || ENV_OUT_DIR="$(canon "$ENV_OUT_DIR")"
[ -z "$ENV_CACHE_DIR" ] || ENV_CACHE_DIR="$(canon "$ENV_CACHE_DIR")"
[ -z "$REQ_OUT_DIR" ] || REQ_OUT_DIR="$(canon "$REQ_OUT_DIR")"
[ -z "$REQ_CACHE_DIR" ] || REQ_CACHE_DIR="$(canon "$REQ_CACHE_DIR")"

# The wrapper loads the env files before every run, so a requested path that differs from
# theirs would be created here and then never used.
env_conflict() {  # env_conflict NAME KEY REQUESTED FROM_ENV_FILE
    local name="$1" key="$2" req="$3" have="$4" src
    [ -n "$req" ] && [ -n "$have" ] && [ "$req" != "$have" ] || return 0
    src="$(env_source "$key")"
    die "$name=$req was requested, but ${src:-an env file} sets $key=$have.
       The env file wins at run time (deploy/vlbaweather-cron.sh loads it before every
       run), so the generator would write to $have, which this installer would not have
       prepared. Either set $key=$req in ${src:-that file} and rerun, or rerun without
       $name to use $have."
}
env_conflict OUT_DIR WEATHER_OUT_DIR "$REQ_OUT_DIR" "$ENV_OUT_DIR"
env_conflict CACHE_DIR WEATHER_CACHE_DIR "$REQ_CACHE_DIR" "$ENV_CACHE_DIR"

if [ -d "$GENTOO_DOCROOT" ]; then                  # Gentoo's www-servers/apache default
    DEFAULT_OUT_DIR="$(canon "$GENTOO_DOCROOT")/vlbaweather"
else                                               # Debian, RHEL and most others
    DEFAULT_OUT_DIR="/var/www/html/vlbaweather"
fi
OUT_DIR="${REQ_OUT_DIR:-${ENV_OUT_DIR:-$DEFAULT_OUT_DIR}}"
CACHE_DIR="${REQ_CACHE_DIR:-${ENV_CACHE_DIR:-$RUN_HOME/.cache/vlbaweather}}"
# These paths end up in a crontab line (run by /bin/sh, where '%' means newline), in sed
# replacements and in env files: allow only plain path characters.
for p in "$OUT_DIR" "$CACHE_DIR" "$REPO" "$RUN_HOME"; do
    case "$p" in
        /*) ;;
        *) die "path must be absolute: $p" ;;
    esac
    case "$p" in
        *[!A-Za-z0-9._/+@,:=-]*) die "path may only contain letters, digits and . _ / + @ , : = -: $(printable "$p")" ;;
    esac
done
# The output directory is public: Apache serves every file in it. So the cache (cached
# replies, and by default the state file, the lock and the cron log) must not lie in it, nor
# the output directory in the cache, and neither may a state, lock or log file set apart.
inside() {  # inside A B: path A equals B or lies below it
    case "$1/" in "${2%/}"/*) return 0 ;; esac
    return 1
}
OUT_REAL="$(realpath -m -- "$OUT_DIR")"
CACHE_REAL="$(realpath -m -- "$CACHE_DIR")"
if inside "$CACHE_DIR" "$OUT_DIR" || inside "$OUT_DIR" "$CACHE_DIR" \
        || inside "$CACHE_REAL" "$OUT_REAL" || inside "$OUT_REAL" "$CACHE_REAL"; then
    die "the cache directory $CACHE_DIR and the output directory $OUT_DIR overlap.
       Apache serves everything in the output directory, so the cached replies, the state
       file, the lock and the log would be public. Give the cache a directory of its own
       outside it (the default is ~$RUN_USER/.cache/vlbaweather) and rerun."
fi
not_public() {  # not_public KEY: stop when the file KEY names in the env files is in the output dir
    local key="$1" f
    f="$(env_lookup "$key")"
    case "$f" in "" | -) return 0 ;; esac
    f="$(canon "$f")"
    case "$f" in /*) ;; *) f="$REPO/$f" ;; esac       # relative: to the checkout, the run's cwd
    if inside "$f" "$OUT_DIR" || inside "$(realpath -m -- "$f")" "$OUT_REAL"; then
        die "$key=$(printable "$f") lies in the output directory $OUT_DIR, which Apache
       serves to anyone. Leave $key unset (it then lives in the cache directory) or
       point it outside $OUT_DIR, and rerun."
    fi
}
not_public WEATHER_LOCK_FILE
not_public VLBA_STATE_FILE
not_public WEATHER_LOG

# What the wrapper will run with: PATH and WEATHER_PYTHON from the env files, else cron's
# usual default PATH (cronie: /usr/bin:/bin). Both are only ever run as RUN_USER (as_run_user),
# so they may come from RUN_USER's own env file; a value the wrapper could not use stops here
# instead of failing every cron run later.
CRON_PATH="$(env_lookup PATH)"
case "$CRON_PATH" in
    "") CRON_PATH="/usr/bin:/bin" ;;
    *[!A-Za-z0-9._/:+-]*)
        die "$(env_source PATH) sets PATH=$(printable "$CRON_PATH"): the env files are not shell scripts, so
       \$PATH, ~ or blanks are not expanded; write the directories out, e.g.
       PATH=/usr/local/bin:/usr/bin:/bin" ;;
esac
PY="$(env_lookup WEATHER_PYTHON)"
case "$PY" in
    "") PY="python3" ;;
    *[!A-Za-z0-9._/+-]*)
        die "$(env_source WEATHER_PYTHON) sets WEATHER_PYTHON=$(printable "$PY"): give an interpreter name
       or absolute path (letters, digits and . _ / + - only), e.g. WEATHER_PYTHON=python3.12" ;;
esac
CRON_LINE="*/30 * * * * $WRAPPER $CRON_TAG"

case "$OUT_DIR" in
    /var/www/html/*)
        if [ -d "$GENTOO_DOCROOT" ]; then
            where="$(env_source WEATHER_OUT_DIR)"
            echo "NOTE: $OUT_DIR is the Debian/RHEL location, but this host has $GENTOO_DOCROOT" \
                 "(Gentoo's default DocumentRoot). The page is then reachable only through the" \
                 "snippet's Alias; to put it under the DocumentRoot instead, set" \
                 "WEATHER_OUT_DIR=$(canon "$GENTOO_DOCROOT")/vlbaweather in ${where:-$SYSTEM_ENV_FILE}" \
                 "and rerun." >&2
        fi ;;
esac
echo "repo:      $REPO"
echo "user:      $RUN_USER ($RUN_GROUP), home $RUN_HOME"
echo "output:    $OUT_DIR"
echo "cache:     $CACHE_DIR"
echo "env file:  $SYSTEM_ENV_FILE"
echo "cron line: $CRON_LINE"

# ---- sanity: the wrapper, python + Pillow, fonts, GLM, cron ------------------------------
[ -x "$WRAPPER" ] || die "$WRAPPER is missing or not executable (chmod 755 it)"
[ -f "$REPO/make_vlba_page.py" ] || echo "WARNING: $REPO/make_vlba_page.py not found" >&2
if [ -f /etc/systemd/system/vlbaweather.timer ]; then
    echo "WARNING: /etc/systemd/system/vlbaweather.timer exists (deploy/install.sh):" \
         "with the cron job too, both run the generator; disable one" \
         "(systemctl disable --now vlbaweather.timer)." >&2
fi

# Code of the run user (WEATHER_PYTHON may come from its own env file) never gets root's
# terminal: stdin is /dev/null and, where setsid(1) can wait for its child (util-linux), it
# runs in a session of its own, so a process it leaves behind cannot read what root types
# next or forge a password prompt from the controlling terminal. Output passes unchanged.
SETSID=""
if command -v setsid >/dev/null 2>&1 && setsid -w true </dev/null >/dev/null 2>&1; then
    SETSID=1
fi
detached() {  # detached CMD...: CMD with stdin from /dev/null, in a new session when possible
    local pid rc=0
    if [ -z "$SETSID" ]; then "$@" </dev/null; return; fi
    # In its own session Ctrl-C at this terminal no longer reaches CMD: pass it on.
    setsid -w "$@" </dev/null &
    pid=$!
    trap 'kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null; wait "$pid"; exit 130' INT TERM
    wait "$pid" || rc=$?
    trap - INT TERM
    return "$rc"
}
as_run_user() {  # as_run_user CMD: run a shell command as RUN_USER with cron's bare environment
    # no exec: in "mkdir X && chmod 0755 X && test -w X" all three must run
    local envcmd="cd / && env -i HOME='$RUN_HOME' LOGNAME='$RUN_USER' USER='$RUN_USER' SHELL=/bin/sh PATH='$CRON_PATH'"
    if [ "$(id -u)" -eq 0 ]; then
        detached su -s /bin/sh "$RUN_USER" -c "$envcmd $1"
    else                          # dry run without root: as this user, with the same env
        detached sh -c "$envcmd $1"
    fi
}
PY_OK=1
if ! as_run_user "$PY -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'" 2>/dev/null; then
    PY_OK=""
    echo "WARNING: '$PY' (PATH=$CRON_PATH, as $RUN_USER) is missing or older than Python 3.9;" \
         "every cron run will fail. Gentoo: emerge --ask dev-lang/python; or set WEATHER_PYTHON" \
         "(and PATH) in $SYSTEM_ENV_FILE." >&2
elif ! as_run_user "$PY -c 'import PIL'" 2>/dev/null; then
    cat >&2 <<MSG
WARNING: '$PY' (as $RUN_USER, PATH=$CRON_PATH) cannot import Pillow: the page will be
         generated WITHOUT radar maps. Pillow must be built for the Python version that
         '$PY' runs ($(printable "$(as_run_user "$PY --version" 2>&1 || true)")):
           Gentoo:  emerge --ask dev-python/pillow   (PYTHON_TARGETS must include that
                    version; or point WEATHER_PYTHON=python3.X in $SYSTEM_ENV_FILE at a
                    version Pillow is built for; see README)
           Debian/Ubuntu: apt install python3-pil    RHEL family: dnf install python3-pillow (EPEL)
           In a virtualenv: /path/to/venv/bin/pip install pillow
MSG
else
    # The map labels want FreeType and a TrueType font; PNG output needs zlib. Ask the
    # renderer's own font list (as in install.sh), as RUN_USER like every other interpreter
    # call here: WEATHER_PYTHON may come from RUN_USER's own env file. The weather package
    # is imported from the checkout, as the generator does.
    rc=0
    as_run_user "$PY -B -c '
import sys
sys.path.insert(0, \"$REPO\")
try:
    from PIL import ImageFont
    from weather.radar import FONT_PATHS
except Exception:
    sys.exit(2)
try:
    from PIL import features
    if not features.check(\"zlib\"):
        sys.exit(4)
    if not features.check(\"freetype2\"):
        sys.exit(3)
except ImportError:
    pass
for p in FONT_PATHS:
    try:
        ImageFont.truetype(p, 12)
    except Exception:
        continue
    sys.exit(0)
sys.exit(1)'" 2>/dev/null || rc=$?
    case "$rc" in
        1) echo "WARNING: no TrueType font for the map labels (DejaVu Sans, Liberation Sans or" \
                "FreeSans); they fall back to Pillow's small default font. Gentoo: emerge --ask" \
                "media-fonts/dejavu  (Debian: fonts-dejavu-core, RHEL: dejavu-sans-fonts)" >&2 ;;
        3) echo "WARNING: Pillow was built without FreeType, so the map labels use its small" \
                "default font. Gentoo: enable USE=truetype for dev-python/pillow and re-emerge it." >&2 ;;
        4) echo "WARNING: Pillow was built without zlib and cannot write PNG maps. Gentoo: enable" \
                "USE=zlib for dev-python/pillow and re-emerge it." >&2 ;;
    esac
fi
# The GLM lightning layer (vlba/glm.py) parses the GOES GLM granules with numpy + h5py
# (netCDF4 also works). Without them the page says lightning is unavailable and the rest
# works, so this is a warning, never fatal.
if [ -n "$PY_OK" ] && ! as_run_user "$PY -c 'import numpy, h5py'" 2>/dev/null \
        && ! as_run_user "$PY -c 'import numpy, netCDF4'" 2>/dev/null; then
    cat >&2 <<MSG
WARNING: the GLM lightning layer needs python3-numpy and python3-h5py (or python3-netcdf4)
         for '$PY' (as $RUN_USER); without them the page says lightning is unavailable.
           Gentoo:  emerge --ask dev-python/numpy dev-python/h5py   (PYTHON_TARGETS as for Pillow)
           Debian/Ubuntu: apt install python3-numpy python3-h5py
           RHEL family:   dnf install python3-numpy python3-h5py
           A virtualenv needs them inside it (no activation needed):
                    /path/to/venv/bin/pip install pillow numpy h5py
                    and WEATHER_PYTHON=/path/to/venv/bin/python3 in $SYSTEM_ENV_FILE
MSG
fi
if command -v getenforce >/dev/null 2>&1 && [ "$(getenforce 2>/dev/null || echo Disabled)" != "Disabled" ]; then
    echo "WARNING: SELinux is on: Apache may only read httpd_sys_content_t; label the output" \
         "directory: chcon -R -t httpd_sys_content_t $OUT_DIR (deploy/install.sh does it persistently)" >&2
fi
HAVE_CRONTAB=1
if ! command -v crontab >/dev/null 2>&1; then
    HAVE_CRONTAB=""
    [ -n "$DRY_RUN" ] || die "no crontab command: install a cron daemon first. Gentoo: $GENTOO_CRON_FIX"
    echo "WARNING: no crontab command here (Gentoo: $GENTOO_CRON_FIX); the preview shows the new line alone" >&2
fi

# ---- 2. directories ----------------------------------------------------------------------
# prepare_dir and root_safe are the same in deploy/install.sh (a test keeps them identical).
UNSAFE_PARENT=""
root_safe() {  # root_safe DIR: every existing ancestor of DIR is owned by root and writable by
               # nobody else, so no other user can swap a path component under root's feet
    local d="$1" uid mode
    while [ "$d" != / ]; do
        d="$(dirname "$d")"
        [ -e "$d" ] || continue
        uid="$(stat -c %u "$d")" && mode="$(stat -c %a "$d")" || return 1
        if [ "$uid" != 0 ] || [ $((0$mode & 022)) -ne 0 ]; then
            UNSAFE_PARENT="$d (owner $(stat -c %U "$d"), mode $mode)"
            return 1
        fi
    done
    return 0
}
prepare_dir() {  # prepare_dir WHAT DIR DEFAULT: DIR (mode 0755) owned by RUN_USER, safely
    local what="$1" dir="$2" default="$3" real owner p link="" why
    # Root decides on DIR as given (canon resolves no link) and acts on it only when no
    # component is a symbolic link: through a link, root would create or hand over whatever
    # the link points to, and whoever owns the link chooses that (the run user can put one
    # at the default cache path in its home). The resolved path is checked too.
    real="$(realpath -m -- "$dir")"
    case "$real" in
        *[!A-Za-z0-9._/+@,:=-]*)
            die "refusing $what $dir: a symbolic link on the way leads to a path with characters
       other than letters, digits and . _ / + @ , : = - ($(printable "$real"))" ;;
    esac
    for p in "$dir" "$real"; do
        case "$p/" in
            /bin/* | /boot/* | /dev/* | /etc/* | /lib/* | /lib32/* | /lib64/* | /libx32/* | /proc/* | \
            /root/* | /run/* | /sbin/* | /sys/* | /usr/* | /var/db/* | /var/log/* | /var/spool/*)
                die "refusing $what $dir ($real): a system location is never handed to $RUN_USER" ;;
        esac
        case "$p" in
            / | /home | /opt | /srv | /tmp | /var | /var/cache | /var/lib | /var/tmp | /var/www | \
            /var/www/html | /var/www/localhost | /var/www/localhost/htdocs | "$RUN_HOME")
                die "refusing $what $dir: use a directory of its own below it, e.g. $dir/vlbaweather" ;;
        esac
    done
    if [ "$real" != "$dir" ]; then
        p="$dir"                                     # name the outermost link on the way
        while [ "$p" != / ]; do
            [ -L "$p" ] && link="$p"
            p="$(dirname "$p")"
        done
        link="${link:-$dir}"
    fi
    if [ -z "$link" ] && root_safe "$dir"; then
        if [ -e "$dir" ]; then
            [ -d "$dir" ] || die "$what $dir exists and is not a directory"
            owner="$(stat -c %U -- "$dir")"
            # the default is compared as written: a link there must not make its target "the default"
            if [ "$owner" != "$RUN_USER" ] && [ "$dir" != "$(realpath -m -s -- "$default")" ]; then
                die "$what $dir already exists and belongs to $owner. This installer takes over
       only the default directory ($default) or one that already belongs to $RUN_USER.
       If $dir is meant for vlbaweather, hand it over yourself and rerun:
         chown $RUN_USER:$RUN_GROUP '$dir' && chmod 0755 '$dir'"
            fi
        fi
        run install -d -m 0755 -o "$RUN_USER" -g "$RUN_GROUP" "$dir"
    else
        # inside space that RUN_USER (or another user) controls, e.g. ~RUN_USER/.cache, or
        # reached through a link: RUN_USER creates it, so no root action ever follows a path
        # somebody else can change
        if [ -n "$link" ]; then
            why="$link is a symbolic link (to $(printable "$(readlink -- "$link" 2>/dev/null || echo '?')")),
       and root never creates or hands over a directory through a link. Remove the link, or,
       if $real is meant for vlbaweather, give that path instead of $dir
       (the argument, or the setting in $SYSTEM_ENV_FILE) and rerun."
        else
            why="Its parent $UNSAFE_PARENT is not owned by root alone, so this
       installer will not create the directory as root. Create it yourself, hand it to
       $RUN_USER, and rerun the installer:
         mkdir -p '$dir' && chown $RUN_USER:$RUN_GROUP '$dir' && chmod 0755 '$dir'"
        fi
        if [ -n "$DRY_RUN" ]; then
            echo "+ su -s /bin/sh $RUN_USER -c \"mkdir -p '$dir' && chmod 0755 '$dir' && test -w '$dir'\""
        elif ! as_run_user "mkdir -p '$dir' && chmod 0755 '$dir' && test -w '$dir'" 2>/dev/null; then
            die "$RUN_USER cannot create or write $what $dir.
       $why"
        fi
    fi
    echo "$(printf '%-10s' "$what") $dir owned by $RUN_USER"
}
prepare_dir "output dir" "$OUT_DIR" "$DEFAULT_OUT_DIR"
prepare_dir "cache dir" "$CACHE_DIR" "$RUN_HOME/.cache/vlbaweather"

# ---- 3. /etc/vlbaweather.env sets both paths ---------------------------------------------
ensure_env_file() {  # ensure_env_file SRC DEST: DEST = SRC + the missing path lines. A new file
                     # is 0640 root:RUN_GROUP (the cron job reads it as RUN_USER; it may hold a
                     # contact address or a key); an existing one keeps its owner and mode.
    local src="$1" dest="$2" add="" key val mode existed=""
    [ -e "$src" ] && existed=1
    for key in WEATHER_OUT_DIR WEATHER_CACHE_DIR; do
        [ -z "$(env_value "$src" "$key")" ] || continue
        if [ "$key" = WEATHER_OUT_DIR ]; then val="$OUT_DIR"; else val="$CACHE_DIR"; fi
        add="${add}${key}=${val}"$'\n'
    done
    if [ "$src" != "$dest" ]; then                 # dry run: work on a copy
        if [ -f "$src" ]; then cp -p "$src" "$dest"; else install -m 0640 /dev/null "$dest"; fi
    elif [ ! -e "$dest" ]; then
        install -m 0640 -o root -g "$RUN_GROUP" /dev/null "$dest"
    fi
    if [ -z "$existed" ]; then
        echo "new file   $SYSTEM_ENV_FILE, mode 0640, owner root, group $RUN_GROUP (the cron job reads it as $RUN_USER)"
    fi
    if [ -n "$add" ]; then
        # never glue the first new line onto a last line that lacks its newline
        if [ -s "$dest" ] && [ -n "$(tail -c 1 "$dest")" ]; then printf '\n' >> "$dest"; fi
        printf '# added by vlbaweather/deploy/install-cron.sh on %s (the cron wrapper and the installer read it)\n%s' \
            "$(date '+%Y-%m-%d')" "$add" >> "$dest"
        echo "appended to $SYSTEM_ENV_FILE:"
        printf '%s' "$add" | sed 's/^/    /'
    else
        echo "unchanged  $SYSTEM_ENV_FILE (sets WEATHER_OUT_DIR and WEATHER_CACHE_DIR)"
    fi
    [ -n "$existed" ] || return 0
    # never widened; but say so when everybody can read it, or the run user cannot
    mode="$(stat -L -c %a "$src" 2>/dev/null || echo 640)"
    if [ $((0$mode & 004)) -ne 0 ]; then
        echo "note: $SYSTEM_ENV_FILE is readable by every local account (mode $mode); it may hold a" \
             "contact address or a key. To restrict it: chgrp $RUN_GROUP '$SYSTEM_ENV_FILE' &&" \
             "chmod 0640 '$SYSTEM_ENV_FILE'" >&2
    fi
    if ! as_run_user "test -r $(printf '%q' "$src")" 2>/dev/null; then
        echo "WARNING: $RUN_USER cannot read $SYSTEM_ENV_FILE (owner $(stat -L -c %U:%G "$src" 2>/dev/null)," \
             "mode $mode), so every cron run stops with an error until it can:" \
             "chgrp $RUN_GROUP '$SYSTEM_ENV_FILE' && chmod 0640 '$SYSTEM_ENV_FILE'" >&2
    fi
}
if [ -n "$DRY_RUN" ]; then
    ensure_env_file "$SYSTEM_ENV_FILE" "$PREVIEW/vlbaweather.env"
    echo "  (preview of the result: $PREVIEW/vlbaweather.env)"
else
    ensure_env_file "$SYSTEM_ENV_FILE" "$SYSTEM_ENV_FILE"
fi

# ---- 4. crontab line ------------------------------------------------------------------------
crontab_cmd() {  # crontab_cmd ARGS...: crontab(1) for RUN_USER
    if [ "$(id -un)" = "$RUN_USER" ]; then crontab "$@"; else crontab -u "$RUN_USER" "$@"; fi
}
cron_read() {  # cron_read FILE: RUN_USER's crontab into FILE (empty when there is none)
    local rc=0 msg
    : > "$1"
    [ -n "$HAVE_CRONTAB" ] || return 0
    crontab_cmd -l > "$1" 2> "$WORK/crontab.err" || rc=$?
    [ "$rc" -eq 0 ] && return 0
    : > "$1"
    msg="$(head -n 1 "$WORK/crontab.err")"
    if grep -qi 'no crontab' "$WORK/crontab.err"; then
        return 0
    elif [ -n "$DRY_RUN" ]; then
        echo "note: cannot read the crontab of $RUN_USER ($msg); the preview shows the new line alone" >&2
    else
        die "cannot read the crontab of $RUN_USER: $msg (if the user simply has none yet and" \
            "your cron says so differently, create an empty one: crontab -u $RUN_USER /dev/null)"
    fi
}
cron_read "$WORK/crontab.old"
# Drop every earlier vlbaweather line (tagged, or calling a vlbaweather wrapper of any
# checkout), keep everything else byte for byte (local-weather-awareness's line among it,
# if the host runs it), and add the current line at the end. Bytes, not characters
# (LC_ALL=C, -a): in a UTF-8 locale GNU grep silently drops a line holding a byte that is
# not valid UTF-8 (a Latin-1 comment, say), and that job would be gone. The count check
# makes sure nothing else was lost.
OLD_CRON_RE1="[[:space:]]${CRON_TAG}[[:space:]]*\$"
OLD_CRON_RE2='/deploy/vlbaweather-cron\.sh'
LC_ALL=C grep -a -v -e "$OLD_CRON_RE1" -e "$OLD_CRON_RE2" \
    "$WORK/crontab.old" > "$WORK/crontab.new" || true
n_old="$(LC_ALL=C grep -a -c '' "$WORK/crontab.old" || true)"
n_ours="$(LC_ALL=C grep -a -c -e "$OLD_CRON_RE1" -e "$OLD_CRON_RE2" "$WORK/crontab.old" || true)"
n_new="$(LC_ALL=C grep -a -c '' "$WORK/crontab.new" || true)"
if [ "$n_new" != "$((n_old - n_ours))" ]; then
    die "filtering the crontab of $RUN_USER went wrong: it has $n_old lines, $n_ours of them
       vlbaweather's, but $n_new other lines were kept instead of $((n_old - n_ours)).
       The crontab is left as it was; compare: crontab -u $RUN_USER -l"
fi
printf '%s\n' "$CRON_LINE" >> "$WORK/crontab.new"
if cmp -s "$WORK/crontab.old" "$WORK/crontab.new"; then
    echo "unchanged  crontab of $RUN_USER"
    [ -z "$DRY_RUN" ] || cp "$WORK/crontab.new" "$PREVIEW/crontab"
elif [ -n "$DRY_RUN" ]; then
    cp "$WORK/crontab.new" "$PREVIEW/crontab"
    echo "+ crontab -u $RUN_USER $PREVIEW/crontab    (the new crontab of $RUN_USER:)"
    sed 's/^/    /' "$PREVIEW/crontab"
else
    crontab_cmd "$WORK/crontab.new"
    echo "installed  crontab line for $RUN_USER: $CRON_LINE"
fi

# ---- 5. is a cron daemon running? ------------------------------------------------------------
cron_daemon() {  # prints the name of a running cron daemon, nothing when none is found
    local name
    if command -v pgrep >/dev/null 2>&1; then
        for name in crond cron cronie fcron dcron; do       # cronie and dcron run as "crond"
            if pgrep -x "$name" >/dev/null 2>&1; then echo "$name"; return 0; fi
        done
        if pgrep -f 'busybox crond' >/dev/null 2>&1; then echo "busybox crond"; fi
        return 0
    fi
    ps -e -o args= 2>/dev/null | awk '
        { n = $1; sub(/.*\//, "", n) }
        n == "crond" || n == "cron" || n == "cronie" || n == "fcron" || n == "dcron" { print n; exit }
        n == "busybox" && $2 == "crond" { print "busybox crond"; exit }' || true
}
DAEMON="$(cron_daemon)"
if [ -n "$DAEMON" ]; then
    echo "cron:      $DAEMON is running"
else
    cat >&2 <<MSG
WARNING: no running cron daemon found (looked for cronie/crond, cron, fcron, dcron, busybox
         crond), so the job will not run. On Gentoo with OpenRC:
           $GENTOO_CRON_FIX
MSG
fi
# (grep -q leaves at the first match; at the end of a pipe that would break the writer's
# pipe, and with pipefail a match could read as none: hence < <(...) here and in render)
if command -v rc-update >/dev/null 2>&1 \
        && ! grep -Eq '^[[:space:]]*(cronie|dcron|fcron|cron|vixie-cron|busybox-crond)[[:space:]]*\|' \
            < <(rc-update show 2>/dev/null); then
    echo "WARNING: no cron service is in an OpenRC runlevel (rc-update show), so cron will not" \
         "start after a reboot: rc-update add cronie default" >&2
fi

# ---- 6. the Apache snippet ----------------------------------------------------------------
sed_escape() { printf '%s' "$1" | sed -e 's/[|&\\]/\\&/g'; }
render() {  # render SRC DEST MODE: fill placeholders, install only if changed
    local src="$1" dest="$2" mode="$3" tmp left
    tmp="$WORK/render.tmp"
    sed -e "s|__OUT_DIR__|$(sed_escape "$OUT_DIR")|g" \
        -e "s|__CACHE_DIR__|$(sed_escape "$CACHE_DIR")|g" \
        -e "s|__REPO__|$(sed_escape "$REPO")|g" \
        -e "s|__USER__|$(sed_escape "$RUN_USER")|g" \
        "$src" > "$tmp"
    if grep -q '__[A-Z_]*__' < <(grep -v '^[[:space:]]*#' "$tmp"); then
        left="$(grep -v '^[[:space:]]*#' "$tmp" | grep -o '__[A-Z_]*__' | sort -u | tr '\n' ' ')"
        die "unrendered placeholder in $src: $left"
    fi
    if [ -f "$dest" ] && cmp -s "$tmp" "$dest"; then
        echo "unchanged  $dest"
    else
        install -D -m "$mode" "$tmp" "$dest"
        echo "installed  $dest"
    fi
}
SNIPPET="$ETC_DIR/apache-vlbaweather.conf"
render "$REPO/deploy/apache-vlbaweather.conf" "$SNIPPET" 0644

# ---- 7. one run now, as cron would do it ----------------------------------------------------
# WEATHER_LOG=- shows this run's output here; an env file that sets WEATHER_LOG wins.
FIRST_RUN="cd / && exec env -i HOME=$RUN_HOME LOGNAME=$RUN_USER USER=$RUN_USER SHELL=/bin/sh PATH=$CRON_PATH WEATHER_LOG=- $WRAPPER"
if [ -n "$DRY_RUN" ]; then
    echo "+ su -s /bin/sh $RUN_USER -c '$FIRST_RUN'"
    echo "  (stdin from /dev/null, in a session of its own when setsid(1) is there: see detached)"
else
    echo "running the generator once as $RUN_USER through the cron wrapper (the first run" \
         "fetches basemap tiles for all twelve sites: allow a few minutes)"
    rc=0
    : > "$WORK/first-run"                          # its time: is status.json of this run?
    detached su -s /bin/sh "$RUN_USER" -c "$FIRST_RUN" || rc=$?
    if [ "$rc" -eq 0 ]; then
        echo "first run: exit status 0"
    else
        echo "WARNING: the first run exited with status $rc (see the lines above)" >&2
    fi
    if [ -r "$OUT_DIR/status.json" ] && [ "$OUT_DIR/status.json" -nt "$WORK/first-run" ]; then
        as_run_user "$PY -c 'import json, sys
d = json.load(open(sys.argv[1]))
print(\"status.json: ok=%s page_written=%s problems: %s\" % (
    d.get(\"ok\"), d.get(\"page_written\"), \"; \".join(d.get(\"problems\") or []) or \"none\"))' \
            '$OUT_DIR/status.json'" 2>/dev/null || true
    fi
fi

# ---- 8. next steps --------------------------------------------------------------------------
if command -v logger >/dev/null 2>&1 && [ -S /dev/log ]; then
    LOGS="syslog, tag vlbaweather:
            grep vlbaweather /var/log/messages (or wherever your syslog writes)"
else
    LOGS="$CACHE_DIR/cron.log (no logger(1) or /dev/log here; install a syslog daemon to use syslog)"
fi
# Values printed into the commands below come from the env files, which root may be about to
# paste into its shell: they are shown only from a file nobody but root (or whoever runs
# this) can change, and only when they are a plain URL or path.
shown_value() {  # shown_value KEY url|path: KEY from the env files, or nothing (with a note)
    local key="$1" kind="$2" val src re
    val="$(env_lookup "$key")"
    [ -n "$val" ] || return 0
    src="$(env_source "$key")"
    if ! file_trusted "$src"; then
        echo "note: $key from $(printable "$src") is not shown: another user can change that file" >&2
        return 0
    fi
    if [ "$kind" = url ]; then
        re='^https?://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~%/+-]*)?$'
    else
        re='^(-|~?/[A-Za-z0-9._/+@,:=-]*)$'
    fi
    if ! [[ "$val" =~ $re ]]; then
        echo "note: $key=$(printable "$val") is not shown: only plain $kind characters are" >&2
        return 0
    fi
    printf '%s' "$val"
}
ENV_LOG="$(shown_value WEATHER_LOG path)"
if [ -n "$ENV_LOG" ]; then
    LOGS="$ENV_LOG (WEATHER_LOG from an env file)"
elif [ -n "$(env_lookup WEATHER_LOG)" ]; then
    LOGS="where WEATHER_LOG in the env files says (see the note above)"
fi
cat <<MSG

Done. cron runs $WRAPPER every 30 minutes as $RUN_USER;
it regenerates $OUT_DIR.
  crontab:  crontab -u $RUN_USER -l
  logs:     $LOGS
  run now:  su -s /bin/sh $RUN_USER -c 'WEATHER_LOG=- $WRAPPER'
  config:   $SYSTEM_ENV_FILE or $RUN_HOME/vlbaweather.env
            (see vlbaweather.env.example; local-weather-awareness's
            /etc/local-weather-awareness.env is not read); rerun this installer after
            changing WEATHER_OUT_DIR / WEATHER_CACHE_DIR.
  update:   git pull (or rsync) in $REPO; the next run uses the new code,
            nothing to restart. Rerun this installer when files under deploy/ changed.

Apache: rendered snippet at $SNIPPET
MSG
APACHE_CONF="<your Apache configuration directory>/vlbaweather.conf"
if [ -d /etc/apache2/vhosts.d ]; then
    APACHE_CONF=/etc/apache2/vhosts.d/vlbaweather.conf
    cat <<MSG
  Gentoo:   cp $SNIPPET $APACHE_CONF
            /etc/init.d/apache2 configtest && rc-service apache2 reload
MSG
elif [ -d /etc/httpd/conf.d ]; then
    APACHE_CONF=/etc/httpd/conf.d/vlbaweather.conf
    cat <<MSG
  cp $SNIPPET $APACHE_CONF
  apachectl configtest && apachectl graceful
MSG
elif [ -d /etc/apache2/conf-available ]; then
    APACHE_CONF=/etc/apache2/conf-available/vlbaweather.conf
    cat <<MSG
  a2enmod headers
  cp $SNIPPET $APACHE_CONF
  a2enconf vlbaweather && apache2ctl configtest && apache2ctl graceful
MSG
else
    echo "  (no /etc/apache2 or /etc/httpd found here: copy it into your Apache configuration)"
fi
DOCROOTS="$(grep -rhE '^[[:space:]]*DocumentRoot[[:space:]]' /etc/apache2 /etc/httpd 2>/dev/null \
            | awk '{ gsub(/"/, "", $2); print $2 }' | sort -u | tr '\n' ' ')" || true
if [ -n "$DOCROOTS" ]; then
    echo "  DocumentRoot(s) configured here: $DOCROOTS"
fi
UNDER_DOCROOT=""
for d in $DOCROOTS; do
    [ "${d%/}/vlbaweather" != "$OUT_DIR" ] || UNDER_DOCROOT="$d"
done
if [ -n "$UNDER_DOCROOT" ]; then
    echo "  $OUT_DIR is <DocumentRoot>/vlbaweather, so /vlbaweather/ works even without the Alias;" \
         "keeping it is harmless, and the snippet also turns off listings and sets cache headers."
else
    echo "  The Alias in the snippet is what maps /vlbaweather/ to $OUT_DIR: install the snippet."
fi
# The page's address: WEATHER_PAGE_URL from the env files, else a guess from this host's name.
PAGE_URL="$(shown_value WEATHER_PAGE_URL url)"
if [ -n "$PAGE_URL" ]; then
    PAGE_BASE="${PAGE_URL%/}"
else
    PAGE_BASE="https://$(hostname -f 2>/dev/null || hostname 2>/dev/null || echo '<your host>')/vlbaweather"
    if [ -z "$(env_lookup WEATHER_PAGE_URL)" ]; then
        echo "  WEATHER_PAGE_URL is not set, so the page footer shows no address: add"
        echo "  WEATHER_PAGE_URL=$PAGE_BASE/ (your public address) to $SYSTEM_ENV_FILE"
    fi
fi
cat <<MSG
  check:    curl -I $PAGE_BASE/
            curl -s $PAGE_BASE/status.json

Uninstall:
  crontab -u $RUN_USER -l | LC_ALL=C grep -a -v '$CRON_TAG\$' | crontab -u $RUN_USER -
  rm -f $APACHE_CONF   (then reload Apache)
  rm -rf '$ETC_DIR' '$SYSTEM_ENV_FILE' '$OUT_DIR' '$CACHE_DIR'
MSG
