#!/usr/bin/env python3
"""Weboldal-fájlletöltő: többszálú, megszakítható és folytatható, GUI-val.

Fő jellemzők
------------
* Oldalátvizsgálás streamelt HTML-elemzéssel (nem épül DOM, konstans memória).
* Többszálú letöltés közös HTTP-kapcsolatkészlettel (keep-alive újrahasznosítás).
* Folytatás HTTP Range + If-Range validátorral: ha a fájl közben megváltozott a
  szerveren, a letöltés újraindul ahelyett, hogy sérült fájl állna össze.
* Az állapot minden pillanatban a lemezen van (.part fájlok + JSON napló),
  így áramszünet vagy összeomlás után is folytatható.
* GUI (tkinter) és parancssori mód (--no-gui) ugyanazzal a maggal.

Követelmény: Python 3.11+, httpx.
    pip install httpx
"""

from __future__ import annotations

import argparse
import codecs
import json
import logging
import os
import re
import stat
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from email.utils import parsedate_to_datetime
from enum import StrEnum
from hashlib import blake2b
from html.parser import HTMLParser
from logging.handlers import RotatingFileHandler
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Final
from urllib.parse import unquote, urldefrag, urljoin, urlparse

# Futásidejű őr: a StrEnum és a match-case miatt 3.11 az alsó határ.
if sys.version_info < (3, 11):  # noqa: UP036
    raise SystemExit(f"Python 3.11 vagy újabb szükséges. Jelenlegi: {sys.version.split()[0]}")

try:
    import httpx
except ModuleNotFoundError as exc:  # pragma: no cover
    raise SystemExit("Hiányzó függőség. Telepítés:\n\n    pip install httpx\n") from exc

__version__ = "2.2"

log = logging.getLogger("letolto")

# --------------------------------------------------------------------------- #
#  Beállítások
# --------------------------------------------------------------------------- #

HOMEPAGE: Final = "https://github.com/manszabi/web_downloader"
USER_AGENT: Final = f"PyLetolto/{__version__} (+{HOMEPAGE})"
FILE_BUFFER: Final = 256 * 1024        # írási puffer: mérve ez a leggyorsabb
FLUSH_SECONDS: Final = 5.0             # el összeomláskor (lásd a README mérését)
AUTOSAVE_SECONDS: Final = 3.0          # az állapotmentés alapüteme
AUTOSAVE_MAX_SECONDS: Final = 30.0     # ennél ritkábban a legnagyobb listánál sem
AUTOSAVE_PER_ITEM: Final = 0.0005      # elemenkénti ráadás (20 000 elem -> 13 mp)
STATE_FILE: Final = "_letoltes_allapot.json"


def _settings_path() -> Path:
    """Windowson a %APPDATA%, máshol a home könyvtár a szokásos hely."""
    appdata = os.environ.get("APPDATA")
    if sys.platform == "win32" and appdata:
        return Path(appdata) / "PyLetolto" / "beallitasok.json"
    return Path.home() / ".letolto_beallitasok.json"


def _log_path() -> Path:
    """A naplófájl a beállítások mellé kerül, ugyanazzal a névadási szokással."""
    appdata = os.environ.get("APPDATA")
    if sys.platform == "win32" and appdata:
        return Path(appdata) / "PyLetolto" / "naplo.log"
    return Path.home() / ".letolto_naplo.log"


SETTINGS_FILE: Final = _settings_path()
LOG_FILE: Final = _log_path()
LOG_MAX_BYTES: Final = 1024 * 1024     # ekkora naplófájlnál jön a rotálás (~10 ezer sor)
LOG_BACKUPS: Final = 3                 # naplo.log.1 .. .3 -> a napló összesen legfeljebb 4 MB
LOG_ROTATE_RETRY: Final = 60.0         # sikertelen rotálás után ennyi ideig nem próbáljuk újra
STATE_VERSION: Final = 2
STATE_BATCH: Final = 1000              # ennyi elem kerül egyszerre sztringbe mentéskor
MAX_RETRIES: Final = 4
MAX_RETRY_AFTER: Final = 30            # a Retry-After fejlécet ennyi másodpercre korlátozzuk
MAX_EXT_LEN: Final = 10                # ennél hosszabb utótagot nem tekintünk kiterjesztésnek
HTTP_OK: Final = 200
HTTP_PARTIAL: Final = 206
# Csak ezekben a válaszokban van fájltartalom. A 202 ("még készül"), a 204 (üres)
# vagy egy cím nélküli 3xx törzsét fájlként elmenteni néma hiba lenne.
HTTP_CONTENT: Final = frozenset({200, 203, 206})
HTTP_RANGE_NOT_SATISFIABLE: Final = 416
HTTP_SERVER_ERROR: Final = 500          # ettől fölfelé a kiszolgáló hibája
ROBOTS_TRIES: Final = 3                # a robots.txt lekérésének próbálkozásai
ROBOTS_RETRY_WAIT: Final = 1.0         # az újrapróbálkozások közti alapszünet (mp)
ROBOTS_MAX_TEXT: Final = 512 * 1024    # ennyi karakternél hosszabb robots.txt-t nem olvasunk
PAGE_TRIES: Final = 3                  # egy lap beolvasásának próbálkozásai
PAGE_RETRY_WAIT: Final = 1.0           # az újrapróbálkozások közti alapszünet (mp)
META_BYTES: Final = 4096               # a lap elején eddig keressük a <meta charset>-et
RETRY_STATUS: Final = frozenset({408, 425, 429, 500, 502, 503, 504})
HTML_EXTS: Final = frozenset({"", ".html", ".htm", ".xhtml", ".php", ".asp",
                              ".aspx", ".jsp", ".cgi", ".shtml"})
MAX_HTML_BYTES: Final = 8 * 1024 * 1024   # ennél nagyobb oldalt nem elemzünk
MAX_THREADS: Final = 32                # a felületen és a magban is ez a felső határ
MAX_DEPTH: Final = 8                   # a bejárási mélység felső határa (felület, parancssor)
SUPERVISOR_TICK: Final = 0.15          # ilyen sűrűn nézi a felügyelő a szálszámot
EXT_COLUMNS: Final = 6             # ennyi kiterjesztés fér egy sorba a panelen
UI_BATCH: Final = 400              # egy frissítési körben feldolgozott események száma
UI_TICK_MS: Final = 150            # a GUI frissítési üteme
EXT_SYNC_MS: Final = 350           # gépelés után ennyivel igazítjuk a panelt a szűrőhöz
UI_ITEM_THROTTLE: Final = 0.3      # egy fájl sorát legfeljebb ilyen sűrűn frissítjük
SPEED_WINDOW: Final = 0.5          # sebességmérés legrövidebb ablaka
LOG_MAX_LINES: Final = 500

# Windows-on foglalt eszköznevek (Microsoft: Naming Files, Paths, and Namespaces)
# A DOS-korból örökölt eszköznevek. A Microsoft dokumentációja a COM0/LPT0 nevet is
# idesorolja, a ¹²³ jeleket pedig számjegynek veszi a Windows; a CONIN$/CONOUT$ a
# konzol két félkész eszköze (a CPython ntpath.isreserved is számol velük).
_WIN_RESERVED: Final = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{d}" for d in "0123456789¹²³"}
    | {f"LPT{d}" for d in "0123456789¹²³"}
)
_ILLEGAL_CHARS: Final = re.compile(r'[<>:"|?*\\/\x00-\x1f]')
_MAX_COMPONENT: Final = 100            # egy útvonalelem max hossza
_MAX_COMPONENT_BYTES: Final = 230      # és bájtban: Linuxon 255 fér el, a .part-tal együtt
# Ezek a fájlok maguk is gzip-tömörítettek (lásd stored_compressed).
GZIP_EXTS: Final = frozenset({".gz", ".tgz", ".svgz"})
MAX_ABS_PATH: Final = 240              # a teljes út korlátja: a Windows MAX_PATH (260) alatt
MAX_REL_PATH: Final = 240              # a célkönyvtáron belüli út ennél hosszabban lapul


class Status(StrEnum):
    PENDING = "várakozik"
    CHECK = "ellenőrzendő"        # a fájl megvan, de a mérete még nincs igazolva
    RUNNING = "letöltés"
    PAUSED = "szünetel"
    DONE = "kész"
    STOPPED = "megszakítva"
    ERROR = "hiba"


STATUS_VALUES: Final = frozenset(str(s) for s in Status)


def known_status(raw: object) -> str:
    """Az állapotfájlból jövő státusz, ismeretlen érték helyett "várakozik".

    A JSON-ba bármi kerülhet (kézi szerkesztés, régebbi vagy újabb verzió); egy
    ismeretlen szöveg a felületen értelmezhetetlen sorként jelenne meg, és a
    kész/nem kész döntéseket is elrontaná.
    """
    text = str(raw)
    return text if text in STATUS_VALUES else str(Status.PENDING)


class Existing(StrEnum):
    """Mi történjék, ha a fájl már ott van a célkönyvtárban."""

    SKIP = "kihagyás"             # meglévő fájl = kész, kérdés nélkül
    VERIFY = "méret-ellenőrzés"   # HEAD kéréssel összeveti a szerveri mérettel
    REDOWNLOAD = "újratöltés"     # mindig letölti újra


class Cancelled(Exception):
    """A felhasználó leállította a munkát."""


class RobotsUnavailable(Exception):
    """A robots.txt nem érhető el, és a beállítás szerint ez teljes tiltás."""


class Retryable(Exception):
    """Átmeneti hiba, újrapróbálható.

    A ``wait`` a kiszolgáló kért várakozása másodpercben (``Retry-After``); ha
    meg van adva, az újrapróbálkozás ezt veszi figyelembe a saját, exponenciális
    várakozása helyett.
    """

    def __init__(self, message: str, wait: float | None = None) -> None:
        super().__init__(message)
        self.wait = wait


class DownloadError(Exception):
    """Végleges hiba egy adott fájlnál."""


def brief(exc: BaseException) -> str:
    """Rövid, felületre való hibaszöveg (a httpx üzenetei többsorosak).

    Nyilvános, mert a felület is ezzel rövidíti a háttérszálak hibáit.
    """
    text = str(exc).strip().splitlines()
    return (text[0] if text else type(exc).__name__)[:120]


# --------------------------------------------------------------------------- #
#  Naplófájl
# --------------------------------------------------------------------------- #

# Két naplózó dolgozik együtt. A "letolto" a program hangja: a figyelmeztetései
# parancssorban a képernyőre is kimennek. A "letolto.naplo" csak a fájlba ír
# (propagate=False), így oda részletesebben lehet naplózni, mint amennyi a
# képernyőn hasznos lenne. A rotáló kezelő mindkettőre felkerül, tehát a
# figyelmeztetések és a hibák sem maradnak ki a naplófájlból.
file_log = logging.getLogger("letolto.naplo")
file_log.propagate = False


class RotatingLog(RotatingFileHandler):
    """Rotáló naplófájl, amely a névcserén nem bukik el.

    Windowson a fájlt fogva tarthatja a víruskereső, egy megnyitott szerkesztő
    vagy a program egy másik példánya, és ilyenkor az átnevezés ``PermissionError``-ral
    elszáll. A rotálás nem ér annyit, hogy emiatt üzenetek vesszenek el vagy
    elszálljon a program: a hibát elnyeljük, a napló tovább nő a régi fájlban, és
    egy percig nem próbálkozunk újra (különben minden egyes sornál próbálnánk).
    """

    def __init__(self, filename: Path, maxBytes: int = 0, backupCount: int = 0,
                 encoding: str = "utf-8", delay: bool = True) -> None:
        super().__init__(filename, maxBytes=maxBytes, backupCount=backupCount,
                         encoding=encoding, delay=delay)
        self._retry_after = 0.0

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        if time.monotonic() < self._retry_after:
            return False
        return bool(super().shouldRollover(record))

    def rotate(self, source: str, dest: str) -> None:
        atomic_replace(Path(source), Path(dest))   # Windowson újrapróbálkozik

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except OSError:
            self._retry_after = time.monotonic() + LOG_ROTATE_RETRY
            if self.stream is None:                # a szülő lezárta, de nem nyitotta újra
                with suppress(OSError):
                    self.stream = self._open()


def setup_file_log(path: Path = LOG_FILE) -> Path | None:
    """A rotáló naplófájl bekapcsolása; a visszatérési érték a fájl helye.

    Napló nélkül is működnie kell a programnak: ha a mappa nem írható (csak
    olvasható profil, teli lemez), a hibát megjegyezzük, és megyünk tovább.
    """
    if file_log.handlers:                          # kétszer ne akasszunk rá kezelőt
        return Path(file_log.handlers[0].baseFilename)   # type: ignore[attr-defined]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingLog(path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS,
                              encoding="utf-8", delay=True)
    except OSError as exc:
        log.warning("A naplófájl nem hozható létre (%s): %s", path, exc)
        return None
    handler.setFormatter(logging.Formatter("%(asctime)s  [%(threadName)s]  %(message)s",
                                           datefmt="%Y-%m-%d %H:%M:%S"))
    for logger in (file_log, log):
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    return path


def close_file_log() -> None:
    """A naplófájl lezárása és leakasztása. Kétszer hívva sem hibázik."""
    handlers = set()
    for logger in (file_log, log):
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handlers.add(handler)
    for handler in handlers:          # ugyanaz a kezelő mindkettőn rajta van
        handler.close()


_URL_PASSWORD: Final = re.compile(r"(://[^/\s:@]*):[^/\s@]+@")


def note(message: str) -> None:
    """Egy sor a naplófájlba. Naplózás nélkül (tesztek) csendben elszáll.

    A címbe írt jelszó (``http://nev:jelszo@gep/``) nem kerül a naplóba.
    """
    file_log.info("%s", _URL_PASSWORD.sub(r"\1:***@", message))


# --------------------------------------------------------------------------- #
#  Segédfüggvények
# --------------------------------------------------------------------------- #

def human(n: float | None) -> str:
    """Bájtszám emberi formában."""
    if not n:
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:  # noqa: PLR2004
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def human_time(sec: float | None) -> str:
    """Másodperc -> ó:pp:mm."""
    if not sec or sec < 0 or sec > 86_400 * 7:
        return "-"
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _stem(name: str) -> str:
    """A név eszköznév-része. A "CON .txt" is a CON eszközt jelenti Windowson,
    ezért a pont előtti szóközöket le kell vágni."""
    return name.partition(".")[0].rstrip(" ").upper()


def safe_component(raw: str) -> str:
    """Egy útvonalelem biztonságossá tétele minden platformon."""
    name = _ILLEGAL_CHARS.sub("_", unquote(raw))
    name = name.rstrip(". ")                      # Windows: nem végződhet ponttal
    if not name or name in {".", ".."}:
        return "_"
    if _stem(name) in _WIN_RESERVED:              # CON.txt is foglalt!
        name = "_" + name
    if len(name) > _MAX_COMPONENT or _byte_len(name) > _MAX_COMPONENT_BYTES:
        root, dot, ext = name.rpartition(".")     # rövidítés, a kiterjesztés megtartva
        ext = f".{ext}" if dot and len(ext) <= MAX_EXT_LEN else ""
        keep = (root or name)[:_MAX_COMPONENT - len(ext) - 9]
        # A Linux bájtban korlátoz: száz ékezetes betű még elfér, száz kínai nem.
        room = _MAX_COMPONENT_BYTES - _byte_len(ext) - 9
        keep = keep.encode("utf-8", "replace")[:room].decode("utf-8", "ignore")
        name = f"{keep}_{_short_hash(name)}{ext}"
    return name


def _byte_len(text: str) -> int:
    return len(text.encode("utf-8", "replace"))


def _short_hash(text: str) -> str:
    """Rövid, de a gyakorlatban ütközésmentes megkülönböztető jel."""
    return blake2b(text.encode(), digest_size=4).hexdigest()


def url_to_relpath(url: str) -> Path:
    """URL -> a célkönyvtáron belüli relatív útvonal, a szerver szerkezetét tükrözve."""
    parts = urlparse(url)
    segments = [safe_component(s) for s in PurePosixPath(parts.path).parts if s != "/"]
    host = safe_component(parts.netloc.rpartition("@")[2])   # név és jelszó nélkül
    # A perjelre végződő cím egy könyvtár "főoldala" (mint a wgetnél): ha
    # magát a könyvtárnevet kapná fájlnévnek, a benne lévő fájlok
    # ("/docs/" mellett "/docs/a.pdf") nem férnének el, mert ugyanazon a néven
    # fájlnak és mappának is kellene lennie.
    if not segments or parts.path.endswith("/"):
        segments.append("index.html")
    if parts.query:                               # ?id=1 -> külön fájl
        root, dot, ext = segments[-1].rpartition(".")
        tag = _short_hash(parts.query)
        segments[-1] = f"{root}_{tag}.{ext}" if dot else f"{segments[-1]}_{tag}"
    rel = Path(host, *segments)
    if len(str(rel)) > MAX_REL_PATH:              # túl hosszú út lapítása
        rel = Path(host, f"{_short_hash(url)}_{segments[-1][-60:]}")
    return rel


def url_ext(url: str) -> str:
    return PurePosixPath(urlparse(url).path).suffix.lower()


def is_valid_url(url: str) -> bool:
    """Teljes http(s) cím-e, amit a HTTP-kliens is elfogad.

    Az urllib megengedőbb a httpx-nél: a hibás portú ("http://gep:port/") vagy
    vezérlőkaraktert tartalmazó címre a kérés ``InvalidURL``-lel szállna el, ami
    nem ``HTTPError``, tehát az egész átvizsgálást magával vinné.
    """
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, ValueError):
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.host)


def parse_content_range_total(value: str | None) -> int | None:
    """'bytes 100-199/1234' vagy 'bytes */1234' -> 1234."""
    if not value:
        return None
    _, _, total = value.partition("/")
    total = total.strip()
    return int(total) if total.isdigit() else None


def parse_content_range_start(value: str | None) -> int | None:
    """'bytes 100-199/1234' -> 100; értelmezhetetlen vagy '*' esetén None."""
    if not value:
        return None
    unit, _, rest = value.strip().partition(" ")
    start, dash, _ = rest.partition("-")
    if unit.lower() != "bytes" or not dash or not start.strip().isdigit():
        return None
    return int(start)


@dataclass(frozen=True, slots=True)
class WritePlan:
    """Hogyan írjuk a fájlt a kapott válasz alapján."""

    mode: str            # "ab" (folytatás) vagy "wb" (elölről)
    offset: int          # ennyi bájt van már a lemezen
    total: int           # a fájl teljes mérete, 0 ha ismeretlen
    resumable: bool      # folytatható-e egy következő próbálkozásnál
    restart: bool        # a szerver eldobta a folytatási kérést


def stored_compressed(url: str, encoding: str) -> bool:
    """Maga a fájl gzip-tömörített, nem csak az átvitel?

    Sok kiszolgáló a ``.tar.gz`` mellé is odaírja a ``Content-Encoding: gzip``
    fejlécet. Kicsomagolva egy ``.tar.gz`` nevű, valójában sima tar maradna a
    lemezen, amit semmi sem nyit meg; a böngészők is érintetlenül mentik.
    """
    return encoding.lower() in ("gzip", "x-gzip") and url_ext(url) in GZIP_EXTS


def pick_validator(headers: httpx.Headers) -> str | None:
    """Mihez kössük a folytatást: erős ETag, Last-Modified, végül gyenge ETag.

    A gyenge ETag (``W/"..."``) az If-Range fejlécben nem használható (RFC 9110
    §13.1.5): a szabványos kiszolgáló erre mindig a teljes fájlt küldi, tehát a
    letöltés sosem folytatódna.
    """
    etag: str = headers.get("etag", "").strip()
    modified: str = headers.get("last-modified", "").strip()
    if etag and not etag.startswith("W/"):
        return etag
    return modified or etag or None


def validator_changed(resp: httpx.Response, validator: str | None) -> bool:
    """Másik változatból való-e a kapott darab, mint amivel a letöltés indult.

    A szabványos kiszolgáló az ``If-Range`` alapján ezt maga eldönti; a gyenge
    ETaget viszont nem küldhetjük el neki, és van, amelyik a fejlécet figyelmen
    kívül hagyja. Ha a válaszban nincs azonosító, nem tudunk ellentmondást mutatni.
    """
    if not validator:
        return False
    is_date = validator.endswith(" GMT")
    current = resp.headers.get("last-modified" if is_date else "etag", "").strip()
    return bool(current) and current.removeprefix("W/") != validator.removeprefix("W/")


def newer_on_server(resp: httpx.Response, part: Path) -> bool:
    """Módosult-e a fájl a kiszolgálón azóta, hogy a ``.part`` utoljára íródott."""
    try:
        modified = parsedate_to_datetime(resp.headers.get("last-modified", ""))
        return modified.timestamp() > part.stat().st_mtime
    except (OSError, ValueError, OverflowError):    # nincs vagy hibás fejléc
        return False


def retry_after(resp: httpx.Response) -> float | None:
    """A kiszolgáló kért várakozása másodpercben (``Retry-After``), korlátozva."""
    wait = resp.headers.get("retry-after", "")
    return min(int(wait), MAX_RETRY_AFTER) if wait.isdecimal() else None


def host_key(url: str) -> str:
    """Gépnév (és a szokásostól eltérő port) az "azonos domain" összevetéséhez.

    A gépnév kis- és nagybetűre érzéketlen (RFC 3986 §3.2.2); a kiírt alapértelmezett
    port és a címbe tett felhasználónév pedig nem tesz belőle másik oldalt.
    """
    parts = urlparse(url)
    try:
        port = parts.port
    except ValueError:                  # hibás port: a cím úgysem használható
        port = None
    host = (parts.hostname or "").removesuffix(".")
    return host if port in (None, {"http": 80, "https": 443}.get(parts.scheme)) \
        else f"{host}:{port}"


def plan_write(resp: httpx.Response, done: int, raw: bool = False) -> WritePlan | None:
    """A válasz fejlécei alapján eldönti, hogyan folytatódjon az írás.

    Ha a szerver tömörítve küld, a Content-Length a tömörített méretre
    vonatkozik, a lemezen levő bájtszám pedig a kicsomagoltra: ilyenkor a
    bájteltolásos folytatás elvileg sem működhet, ezért letiltjuk. Kivétel a
    ``raw``: ilyenkor a tömörített bájtok maguk a fájl (``stored_compressed``).

    A 206-os válasznál a ``Content-Range`` kezdetét is összevetjük azzal, amit
    kértünk: egy hibás kiszolgáló vagy gyorsítótár más tartományt is küldhet, és
    azt a ``.part`` végére fűzve csendben sérült fájl állna össze. Ha a válasz a
    fájl elejétől jön, elölről írunk; ha máshonnan, a válasz használhatatlan
    (``None``), és a hívó a folytatás nélküli újratöltést választja.
    """
    encoding = resp.headers.get("content-encoding", "identity").lower()
    encoded = encoding not in ("", "identity") and not raw
    no_ranges = resp.headers.get("accept-ranges", "").lower() == "none"
    length = resp.headers.get("content-length", "")
    declared = int(length) if length.isdigit() else 0

    if resp.status_code == HTTP_PARTIAL:
        content_range = resp.headers.get("content-range")
        total = parse_content_range_total(content_range)
        start = parse_content_range_start(content_range)
        if start is None and done:                 # nem tudni, honnan való a darab
            return None
        if start is not None and start != done:
            if start != 0:
                return None
            return WritePlan(mode="wb", offset=0, total=total or declared,
                             resumable=not (encoded or no_ranges), restart=True)
        return WritePlan(mode="ab", offset=done,
                         total=total if total is not None else done + declared,
                         resumable=not (encoded or no_ranges), restart=False)
    return WritePlan(mode="wb", offset=0, total=0 if encoded else declared,
                     resumable=not (encoded or no_ranges), restart=True)


def atomic_replace(src: Path, dst: Path, attempts: int = 5) -> None:
    """Fájl végleges helyre mozgatása.

    Windowson a víruskereső, a keresőindexelő vagy egy előnézeti panel
    átmenetileg fogva tarthatja a fájlt, és a csere ``PermissionError``-ral
    elszáll. Ilyenkor rövid várakozás után újrapróbáljuk; Linuxon és macOS-en
    ez az ág gyakorlatilag sosem fut le.
    """
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.15 * 2 ** attempt)


def disk_size(path: Path) -> int | None:
    """A fájl mérete a lemezen, vagy None, ha nincs meg (egy mappa nem fájl).

    Az ``exists()`` + ``stat()`` páros kétszer kérdezi meg ugyanazt az
    operációs rendszertől, és a két hívás közt a fájl el is tűnhet (verseny).
    Egyetlen ``stat()`` mindkettőt megválaszolja: húszezer elem visszatöltése
    így negyvenezer helyett húszezer rendszerhívás.
    """
    try:
        info = path.stat()
    except OSError:                     # nincs meg, vagy nem olvasható a mappa
        return None
    return info.st_size if stat.S_ISREG(info.st_mode) else None


def fit_path(outdir: Path, rel: Path, limit: int = MAX_ABS_PATH) -> Path:
    """A teljes útvonalat a Windows 260 karakteres korlátja alá szorítja.

    Szándékosan minden rendszeren ugyanígy viselkedik, hogy a Linuxon vagy
    macOS-en letöltött mappa Windowson is használható maradjon.
    """
    if len(str(outdir / rel)) <= limit:
        return rel
    ext = rel.suffix if len(rel.suffix) <= MAX_EXT_LEN else ""
    flat = Path(f"{rel.stem[:40]}_{_short_hash(rel.as_posix())}{ext}")
    if len(str(outdir / flat)) <= limit:
        return flat
    return Path(f"{_short_hash(rel.as_posix())}{ext}")     # végső esetben csak a jel


_spawned: list[subprocess.Popen[bytes]] = []


def spawn_detached(command: str | list[str]) -> None:
    """Külső program indítása úgy, hogy a felület ne várjon rá.

    A korábban indítottak közül a már befejezetteket begyűjtjük: enélkül
    POSIX-on minden egyes megnyitás után zombi folyamat maradna a program
    végéig. A saját munkamenet és az elnyelt kimenet azt szolgálja, hogy a
    fájlkezelő ne írjon a konzolunkra, és ne kapja meg a mi Ctrl+C-nket.
    """
    _spawned[:] = [proc for proc in _spawned if proc.poll() is None]
    _spawned.append(subprocess.Popen(
        command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True))        # Windowson a subprocess figyelmen kívül hagyja


def open_in_file_manager(path: Path) -> None:
    """Célmappa megnyitása az operációs rendszer fájlkezelőjében."""
    try:
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            spawn_detached(["open", str(path)])
        else:
            spawn_detached(["xdg-open", str(path)])
    except OSError as exc:
        log.warning("A mappa megnyitása nem sikerült: %s", exc)


def explorer_select_command(path: Path) -> str:
    """Az Intéző parancssora, amellyel a fájlra állva nyílik meg egy új ablak.

    Két buktatót kerül meg:

    * Az idézőjel csakis a `/select,` *után* jó. A listás Popen-alak a szóközös
      úton (pl. ``C:\\Users\\Kis Béla\\...``) az egész paramétert idézőjelbe tenné
      (``explorer "/select,C:\\..."``), amitől az Intéző nem a kért fájlt jelöli
      ki, hanem a Dokumentumok mappát nyitja meg.
    * Az explorer.exe teljes úttal indul: név szerint hívva a CreateProcess a
      *futó folyamat aktuális könyvtárát* is végignézi, így egy letöltött,
      odakerült explorer.exe indulhatna el helyette.
    """
    explorer = PureWindowsPath(os.environ.get("WINDIR", "C:\\Windows"), "explorer.exe")
    return f'"{explorer}" /select,"{path}"'


def reveal_in_file_manager(path: Path) -> None:
    """Egy fájl megmutatása a fájlkezelőben, lehetőleg kijelölve.

    Ha a fájl még nincs meg, vagy a rendszer nem tud kijelölni, a mappáját nyitjuk meg.
    """
    if path.is_file():
        try:
            if sys.platform == "win32":
                # Egyetlen sztringként adjuk át: a CreateProcess pontosan ezt kapja,
                # nem fut se cmd.exe, se shell, ami újraértelmezné az idézőjeleket.
                spawn_detached(explorer_select_command(path))
                return
            if sys.platform == "darwin":
                spawn_detached(["open", "-R", str(path)])
                return
        except OSError as exc:
            log.warning("A fájl megmutatása nem sikerült: %s", exc)
    open_in_file_manager(path.parent if path.parent.is_dir() else path)


def make_client(threads: int, timeout: float = 30.0) -> httpx.Client:
    """Szálak közt megosztott HTTP-kliens, a szálszámhoz igazított kapcsolatkészlettel."""
    return httpx.Client(
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,          # httpx alapból NEM követi az átirányítást
        timeout=httpx.Timeout(timeout, connect=15.0),
        # A felső határhoz méretezzük, hogy a szálszám menet közbeni növelése
        # ne akadjon el a kapcsolatkészleten. Ezek felső korlátok, nem előfoglalás.
        limits=httpx.Limits(max_connections=max(threads, MAX_THREADS) + 2,
                            max_keepalive_connections=max(threads, MAX_THREADS)),
    )


# --------------------------------------------------------------------------- #
#  Streamelt hivatkozás-kigyűjtés (nem épít DOM-ot)
# --------------------------------------------------------------------------- #

class LinkExtractor(HTMLParser):
    """Csak a hivatkozásokat gyűjti ki, a dokumentumot nem tartja meg.

    Mérésünk szerint a bs4+html.parser párosnál ~7x gyorsabb, és nem használ
    mérhető többletmemóriát, mert nem épül fából álló objektumszerkezet.
    """

    _ATTR_OF: Final = {"a": "href", "area": "href", "link": "href",
                       "img": "src", "source": "src", "video": "src",
                       "audio": "src", "embed": "src", "iframe": "src",
                       "frame": "src", "track": "src", "object": "data"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.base: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "base":
            # A HTML szabvány szerint csak az első <base href> érvényes.
            for key, val in attrs:
                if key == "href" and val and val.strip() and self.base is None:
                    self.base = val.strip()
            return
        wanted = self._ATTR_OF.get(tag)
        if wanted is None:
            return
        for key, val in attrs:
            if key == wanted and val and val.strip():
                self.links.append(val.strip())      # a böngészők is levágják
                return

    def handle_data(self, data: str) -> None:      # nem tároljuk a szöveget
        return

    def parse_html_declaration(self, i: int) -> int:
        """Hibás ``<![...`` jelölésnél is menjen tovább, ahogy a böngészők.

        A 2025 közepe előtti Python-kiadások (a 3.11 és a 3.12 utolsó windowsos
        telepítője is ilyen) erre ``AssertionError``-t dobnak: egyetlen elrontott
        lap az egész átvizsgálás eredményét elvinné.
        """
        try:
            return super().parse_html_declaration(i)
        except AssertionError:
            return self.parse_bogus_comment(i)


_META_CHARSET: Final = re.compile(rb"<meta[^>]*?charset\s*=\s*[\"']?\s*([\w.:-]+)", re.IGNORECASE)


def page_encoding(declared: str | None, head: bytes) -> str:
    """A lap kódolása a HTML szabvány sorrendjében: BOM, HTTP-fejléc, ``<meta>``.

    A régebbi magyar oldalak nagy része iso-8859-2 vagy windows-1250, és ezt csak
    a lapon belül jelöli. UTF-8-nak olvasva az ékezetes fájlnevek a hivatkozásban
    helyettesítő jellé válnának, és a letöltésük biztosan 404 lenne.
    """
    if head.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    if declared is None:
        found = _META_CHARSET.search(head[:META_BYTES])
        declared = found[1].decode("ascii", "ignore") if found else None
        if declared and declared.lower().startswith(("utf-16", "utf-32")):
            declared = None            # ha igaz volna, a <meta> sem lenne olvasható
    try:
        bytes(4).decode(declared or "utf-8")   # az üres bájtsorra a Python nem ellenőriz
    except (LookupError, ValueError):          # ismeretlen vagy nem szöveges kódolás
        return "utf-8"
    return declared or "utf-8"


# --------------------------------------------------------------------------- #
#  Átvizsgálás
# --------------------------------------------------------------------------- #

CHECKED_MARK: Final = "☑"
UNCHECKED_MARK: Final = "☐"
NO_EXT_LABEL: Final = "(nincs kiterjesztés)"
HTML_LABEL: Final = "html"
# Az üres mező "minden kiterjesztést" jelent, ezért az "egyetlen sem" állapotnak
# saját jelölés kell. Egyetlen valódi címkére sem illik, így a szűrés üresen tér vissza.
NONE_TOKEN: Final = "(egyik sem)"


def ext_label(url: str, is_page: bool = False) -> str:
    """A felületen megjelenő kiterjesztés-címke. A HTML-oldalak mindig 'html'."""
    if is_page:
        return HTML_LABEL
    ext = url_ext(url).lstrip(".")
    return ext or NO_EXT_LABEL


def item_label(item: Item) -> str:
    """Egy elem kiterjesztés-címkéje. Régi állapotfájlban még nem volt eltárolva,
    ilyenkor a címből képezzük, hogy a szűrés akkor is működjön."""
    return item.label or ext_label(item.url)


@dataclass(slots=True)
class ScanResult:
    """Az átvizsgálás nyers eredménye: minden megtalált cím, szűrés nélkül."""

    files: list[str] = dataclass_field(default_factory=list)   # nem HTML tartalmak
    pages: list[str] = dataclass_field(default_factory=list)   # bejárt HTML oldalak

    @property
    def failed(self) -> bool:
        """Már a kezdőoldalt sem sikerült beolvasni (különben az itt szerepelne)."""
        return not self.files and not self.pages

    @property
    def all_urls(self) -> list[str]:
        return [*self.files, *self.pages]

    def by_extension(self) -> dict[str, list[str]]:
        """Kiterjesztés -> a hozzá tartozó címek, ábécésorrendben."""
        groups: dict[str, list[str]] = {}
        for url in self.files:
            groups.setdefault(ext_label(url), []).append(url)
        for url in self.pages:
            groups.setdefault(HTML_LABEL, []).append(url)
        return dict(sorted(groups.items(), key=lambda kv: (kv[0] == NO_EXT_LABEL, kv[0])))


def parse_ext_filter(text: str) -> set[str]:
    """A "Kiterjesztések" mező szövegéből a keresett címkék halmaza.

    A "*.pdf" és a pontosvesszős felsorolás is érthető, tehát el is fogadjuk.
    """
    return {e.strip().lstrip("*.").lower() for e in re.split("[,;]", text) if e.strip()}


def choose_labels(labels: Iterable[str], wanted: set[str], want_html: bool) -> set[str]:
    """A megadott (kézzel beírt) kérésnek megfelelő kiterjesztés-címkék.

    Üres kérés esetén minden címke kell, a HTML kivételével - azt külön
    kapcsoló szabályozza, mert a legtöbb esetben nem a lapok kellenek.
    """
    known = set(labels)
    chosen = {lab for lab in known if lab.lower() in wanted} if wanted else set(known)
    if want_html:
        chosen.add(HTML_LABEL)
    else:
        chosen.discard(HTML_LABEL)
    return chosen & known


def text_representable(label: str) -> bool:
    """Kifejezhető-e a címke a vesszővel tagolt mezőben?

    A vesszőt tartalmazó utótag (pl. a "fajl.a,b" címéből képzett "a,b") nem az:
    a mező két külön kiterjesztésnek olvasná. Az ilyen ritka címkét ezért csak a
    saját jelölőnégyzete vezérli, a mező nem ír bele és nem is veszi el.
    """
    return "," not in label


def ext_filter_text(labels: Iterable[str]) -> str:
    """A kipipált címkékből a mezőbe illő szöveg - mintha kézzel írták volna be.

    A HTML-t külön jelölőnégyzet kezeli, ezért kimarad. Ha semmi sincs
    kipipálva, jelezni kell: az üres mező ugyanis "minden kiterjesztést" jelent.
    """
    picked = [lab for lab in labels if lab != HTML_LABEL and text_representable(lab)]
    return ", ".join(picked) if picked else NONE_TOKEN


def matching_extensions(result: ScanResult, wanted: set[str], want_html: bool) -> set[str]:
    """A talált címkék közül a kért kiterjesztésekhez tartozók."""
    return choose_labels(result.by_extension(), wanted, want_html)


# --------------------------------------------------------------------------- #
#  robots.txt (RFC 9309)
# --------------------------------------------------------------------------- #

# A saját terméknevünk; a robots.txt csoportfejlécei ehhez illeszkednek.
ROBOTS_TOKEN: Final = USER_AGENT.split("/")[0]


@dataclass(frozen=True, slots=True)
class RobotsRule:
    """Egy Allow/Disallow sor: illeszkedési minta és a specifikusság mértéke."""

    pattern: re.Pattern[str]
    length: int          # a nyers minta hossza - ez dönt az ütköző szabályok közt
    allow: bool


class RobotsRules:
    """Egy kiszolgáló robots.txt-jének ránk vonatkozó szabályai (RFC 9309).

    A szabvány két ponton tér el az egyszerű, prefixes olvasattól:

    * a mintában a ``*`` tetszőleges karaktersort, a záró ``$`` a cím végét
      jelenti (§2.2.2);
    * nem az első illeszkedő sor dönt, hanem a leghosszabb minta, és azonos
      hossz esetén az ``Allow`` nyer (§2.2.2). Enélkül az ``Allow`` sosem tudná
      felülírni a nála tágabb ``Disallow``-ot, azaz értelmét vesztené.
    """

    def __init__(self, rules: Iterable[RobotsRule] = ()) -> None:
        # Fájlonként egyszer rendezünk: leghosszabb minta elöl, azonos hossznál
        # az Allow. Így a döntés az ELSŐ illeszkedéssel lezárul, nem kell minden
        # címnél az összes szabályt végignézni (több ezer soros robots.txt és
        # több ezer cím esetén ez a szorzat tűnik el).
        self._rules = tuple(sorted(rules, key=lambda r: (-r.length, not r.allow)))

    # -- feldolgozás ------------------------------------------------------
    @classmethod
    def parse(cls, text: str, token: str = ROBOTS_TOKEN) -> RobotsRules:
        """A fájlból a ránk vonatkozó csoport szabályai.

        A csoportokat a ``User-agent`` sorok nyitják; egy szabálysor után
        következő ``User-agent`` már új csoportot kezd. Az azonos nevű
        csoportok összeolvadnak, az ismeretlen kulcsok (Sitemap, Crawl-delay)
        kimaradnak.
        """
        groups: dict[str, list[RobotsRule]] = {}
        agents: list[str] = []      # az épp nyitott csoport fejlécei
        in_header = True            # még a csoport fejlécénél tartunk?

        # A Jegyzettömb a fájl elejére BOM-ot ír; vele az első User-agent sor
        # ismeretlen kulcs lenne, és a teljes első csoport tiltásai elvesznének.
        for raw in text.removeprefix("\ufeff").splitlines():
            line = raw.split("#", 1)[0].strip()
            key, sep, value = line.partition(":")
            if not sep:
                continue
            key, value = key.strip().lower(), value.strip()

            if key == "user-agent":
                if not in_header:   # az előző csoport lezárult
                    agents, in_header = [], True
                if value:
                    agents.append(value.lower())
                    groups.setdefault(value.lower(), [])
                continue

            if key not in {"allow", "disallow"}:
                continue
            in_header = False
            rule = cls._rule(value, allow=key == "allow")
            if rule is None:        # üres vagy értelmezhetetlen minta
                continue
            for agent in agents:    # csoportfej nélküli szabály sehová nem tartozik
                groups[agent].append(rule)

        return cls(groups.get(cls._best_group(groups, token), ()))

    @staticmethod
    def _best_group(groups: dict[str, list[RobotsRule]], token: str) -> str:
        """A terméknevünkre illeszkedő leghosszabb csoportnév, egyébként a "*"."""
        token = token.lower()
        best = ""
        for agent in groups:
            if agent != "*" and token.startswith(agent) and len(agent) > len(best):
                best = agent
        return best or "*"

    @staticmethod
    def _rule(value: str, *, allow: bool) -> RobotsRule | None:
        """Egy szabálysor értékéből minta, vagy None, ha a sor nem szabály.

        Az üres érték nem tiltás és nem is engedés, a "/" vagy "*" jellel nem
        kezdődő útvonal pedig érvénytelen - mindkettő figyelmen kívül marad.
        """
        if not value or not value.startswith(("/", "*")):
            return None
        body, tail = (value[:-1], r"\Z") if value.endswith("$") else (value, "")
        # A "*" mentén darabolunk, és csak a darabokat oldjuk fel: így a %2A
        # nem válik joker jellé.
        regex = ".*".join(re.escape(unquote(part)) for part in body.split("*"))
        return RobotsRule(re.compile(regex + tail, re.DOTALL), len(value), allow)

    # -- döntés -----------------------------------------------------------
    def allowed(self, url: str) -> bool:
        """Bejárható-e a cím? Ha egyik szabály sem illeszkedik, igen."""
        parts = urlparse(url)
        path = unquote(parts.path or "/")
        if parts.query:
            path += "?" + unquote(parts.query)
        for rule in self._rules:      # rendezett: az első találat a mérvadó
            if rule.pattern.match(path):
                return rule.allow
        return True


@dataclass(frozen=True, slots=True)
class Page:
    """Egy beolvasott HTML lap: végleges cím, a feloldás alapja és a hivatkozások."""

    url: str             # az átirányítások utáni cím
    base: str            # a relatív hivatkozások alapja (<base href> vagy az url)
    links: list[str]


@dataclass(slots=True)
class ScanConfig:
    root: str
    depth: int = 0
    same_host: bool = True
    respect_robots: bool = True
    stop_on_robots_error: bool = False   # elérhetetlen robots.txt: leállás vagy folytatás
    max_pages: int = 500


class Scanner:
    """Szélességi bejárás; a nem HTML válaszok testét el sem olvassa."""

    def __init__(self, cfg: ScanConfig, client: httpx.Client,
                 on_log: Callable[[str], None], stop: threading.Event) -> None:
        self.cfg = cfg
        self.client = client
        self.on_log = on_log
        self.stop = stop
        self._robots: dict[str, RobotsRules] = {}

    # -- robots.txt ------------------------------------------------------
    def _fetch_robots(self, origin: str) -> RobotsRules:
        """A kiszolgáló szabályai; elérhetetlen fájl esetén a beállítás dönt.

        Az RFC 9309 §2.3.1.4 különbséget tesz a kétféle hiba között: a 4xx azt
        jelenti, hogy *nincs* szabály (minden bejárható), az 5xx viszont azt,
        hogy *nem tudjuk*, mi a szabály - ez teljes tiltást kíván. Egy villanásnyi
        szerverhiba ne döntsön ekkorát, ezért előbb néhányszor újrapróbáljuk; a
        hálózati hibát (időtúllépés, megszakadt kapcsolat) ugyanígy kezeljük,
        mert az is "nem tudjuk".
        """
        reason = ""
        for attempt in range(1, ROBOTS_TRIES + 1):
            try:
                with self.client.stream("GET", f"{origin}/robots.txt", timeout=10.0) as resp:
                    if resp.status_code == HTTP_OK:
                        return RobotsRules.parse(self._robots_text(resp))
                    if resp.status_code < HTTP_SERVER_ERROR:
                        return RobotsRules()   # nincs robots.txt -> nincs tiltás
                    reason = f"HTTP {resp.status_code}"
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                reason = type(exc).__name__
            if attempt < ROBOTS_TRIES:
                self.on_log(f"A robots.txt nem érhető el ({reason}) - {attempt}. kísérlet, "
                            f"újrapróbálom: {origin}")
                if self.stop.wait(ROBOTS_RETRY_WAIT * attempt):
                    raise Cancelled
        if self.cfg.stop_on_robots_error:
            raise RobotsUnavailable(
                f"A(z) {origin} robots.txt-je {ROBOTS_TRIES} próbálkozásra sem érhető el "
                f"({reason}), az átvizsgálás leáll.")
        self.on_log(f"A(z) {origin} robots.txt-je nem érhető el ({reason}), "
                    "az átvizsgálás folytatódik.")
        return RobotsRules()

    @staticmethod
    def _robots_text(resp: httpx.Response) -> str:
        """A robots.txt szövege, korlátos mérettel.

        Az RFC 9309 §2.5 legalább 500 KiB feldolgozását várja el; ennél többet
        jóindulatú kiszolgáló nem küld, egy rosszindulatútól viszont ugyanúgy
        nem akarjuk a memóriát félteni, mint a túl nagy HTML lapoknál. A levágott
        utolsó sor fél szabály lehetne, ezért azt eldobjuk.

        A korlátot bájtban mérjük (``num_bytes_downloaded``), mert az RFC is
        bájtban fogalmaz: a karakterek számlálása többbájtos kódolásnál a
        megengedettnél többet olvasna be.
        """
        parts: list[str] = []
        for chunk in resp.iter_text(64 * 1024):
            parts.append(chunk)
            if resp.num_bytes_downloaded >= ROBOTS_MAX_TEXT:
                text = "".join(parts)
                return text[:text.rfind("\n") + 1]
        return "".join(parts)

    def _allowed(self, url: str) -> bool:
        if not self.cfg.respect_robots:
            return True
        parts = urlparse(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            self._robots[origin] = self._fetch_robots(origin)
        return self._robots[origin].allowed(url)

    @staticmethod
    def _looks_like_page(url: str) -> bool:
        """Bejárható lapnak látszik-e. A kiterjesztés nélküli címeket a
        Content-Type dönti el, ezért azok is idekerülnek."""
        return url_ext(url) in HTML_EXTS

    # -- oldal beolvasása -------------------------------------------------
    def _read_page(self, url: str) -> Page | bool:
        """A lap hivatkozásai; ``True``, ha a cím nem HTML (tehát fájl), és
        ``False``, ha nem sikerült elérni.

        Az átmeneti hibát néhányszor újrapróbáljuk, ahogy a robots.txt-nél is: egy
        kihagyott lappal az összes rajta lévő hivatkozás is kimaradna.
        """
        for attempt in range(1, PAGE_TRIES + 1):
            try:
                return self._fetch_page(url)
            except Retryable as exc:
                if attempt == PAGE_TRIES:
                    self.on_log(f"{exc}: {url}")
                    break
                self.on_log(f"{exc} - {attempt}. kísérlet, újrapróbálom: {url}")
                wait = PAGE_RETRY_WAIT * attempt if exc.wait is None else exc.wait
                if self.stop.wait(wait):
                    raise Cancelled from None
        return False

    def _fetch_page(self, url: str) -> Page | bool:
        """Egyetlen kísérlet; az átmeneti hiba ``Retryable`` kivétel.

        A hibás (4xx/5xx, hálózati hiba) cím nem fájl: ha annak vennénk, a
        listában egy biztosan elbukó letöltés jelenne meg helyette.

        A választ streamelve olvassuk: ha a Content-Type nem HTML, egyetlen
        bájtot sem töltünk le a törzsből. Az XML-t nem vesszük lapnak: a
        hivatkozás-kigyűjtő a HTML elemeit keresi, egy SVG kép vagy RSS-csatorna
        így csak tévesen kerülne a "html" csoportba.
        """
        try:
            with self.client.stream("GET", url, timeout=25.0) as resp:
                if resp.status_code in RETRY_STATUS:
                    raise Retryable(f"HTTP {resp.status_code}", retry_after(resp))
                if resp.status_code not in HTTP_CONTENT:
                    self.on_log(f"HTTP {resp.status_code}: {url}")
                    return False
                ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if "html" not in ctype:
                    return True
                parser = LinkExtractor()
                decoder: codecs.IncrementalDecoder | None = None
                size = 0
                for chunk in resp.iter_bytes(64 * 1024):
                    if self.stop.is_set():
                        raise Cancelled
                    if decoder is None:
                        name = page_encoding(resp.charset_encoding, chunk)
                        decoder = codecs.getincrementaldecoder(name)(errors="replace")
                    parser.feed(decoder.decode(chunk))
                    # Bájtban mérünk (a konstans is az), és a kicsomagolt méretet:
                    # egy jól tömöríthető lap a hálózaton jóval kisebbnek látszik.
                    size += len(chunk)
                    if size > MAX_HTML_BYTES:
                        self.on_log(f"Túl nagy oldal, félbehagyva: {url}")
                        break
                parser.close()
                final = str(resp.url)
                base = urljoin(final, parser.base) if parser.base else final
                return Page(final, base, parser.links)
        except (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError) as exc:
            raise Retryable(f"Megszakadt kapcsolat ({brief(exc)})") from exc
        # Az elérhetetlen gépre és a némán várakoztatóra nem várunk háromszor.
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            self.on_log(f"Hiba az oldal olvasásakor ({url}): {brief(exc)}")
            return False

    # -- bejárás ----------------------------------------------------------
    def _absolute_links(self, links: Iterable[str], base: str,
                        hosts: set[str]) -> Iterator[str]:
        """A nyers hivatkozásokból abszolút, szűrt http(s) címeket ad vissza.

        A ``hosts`` a ``host_key`` szerinti neveket tartalmazza.
        """
        for raw in links:
            if raw.startswith("#"):          # ugyanaz a lap, nincs mit nézni
                continue
            # A "mappa\\fajl.pdf" alakot a böngészők is perjelnek olvassák; a
            # kérdőjel után viszont a visszaperjel már valódi jel.
            head, mark, query = raw.partition("?")
            try:
                full = urldefrag(urljoin(base, head.replace("\\", "/") + mark + query)).url
                parts = urlparse(full)
            except ValueError:               # pl. hibás IPv6-cím: "http://[::1"
                continue
            # A javascript:, mailto:, data:, tel: és társaik itt esnek ki.
            if parts.scheme not in ("http", "https"):
                continue
            if self.cfg.same_host and host_key(full) not in hosts:
                continue
            yield full if parts.path else parts._replace(path="/").geturl()

    @dataclass(slots=True)
    class _Crawl:
        """A bejárás munkaállapota egy helyen."""

        result: ScanResult
        visited: set[str]           # amit már megnyitottunk
        queued: set[str]            # amit már betettünk a sorba (a duplikátum ellen)
        seen_files: set[str]
        skipped: dict[str, str]     # kihagyott cím -> miért (robots.txt vagy hibás)
        todo: deque[tuple[str, int]]
        hosts: set[str]             # a "saját" gépnevek (lásd host_key)

    def run(self) -> ScanResult:
        """A bejárás fő ciklusa: minden megtalált címet visszaad, szűrés nélkül.

        A szűrés tudatosan a felhasználóra marad, hogy az átvizsgálás után a
        talált kiterjesztések közül lehessen válogatni.
        """
        note(f"Átvizsgálás indul: {self.cfg.root} (mélység {self.cfg.depth}, "
             f"{'csak azonos domain' if self.cfg.same_host else 'bármely domain'}, "
             f"robots.txt: {'betartva' if self.cfg.respect_robots else 'figyelmen kívül'})")
        parts = urlparse(urldefrag(self.cfg.root).url)
        root = parts._replace(path=parts.path or "/").geturl()   # "http://gep" = "http://gep/"
        crawl = self._Crawl(result=ScanResult(), visited=set(), queued={root},
                            seen_files=set(), skipped={}, todo=deque([(root, 0)]),
                            hosts={host_key(root)})
        result, visited, seen_files, todo = (crawl.result, crawl.visited,
                                             crawl.seen_files, crawl.todo)

        while todo and not self.stop.is_set() and len(visited) < self.cfg.max_pages:
            url, depth = todo.popleft()
            url = urldefrag(url).url
            if url in visited:
                continue
            visited.add(url)
            try:
                if not self._allowed(url):
                    self.on_log(f"robots.txt tiltja: {url}")
                    continue

                page = self._read_page(url)
                if page is False:                  # elérhetetlen: nem is fájl
                    continue
                if page is True:                   # nem HTML -> maga is fájl
                    if url not in seen_files:
                        seen_files.add(url)
                        result.files.append(url)
                    continue
                assert isinstance(page, Page)      # a mypy kedvéért: más nem jöhet

                result.pages.append(url)           # ez egy letölthető HTML lap
                if url == root:
                    # A kezdőlap átirányíthat másik gépnévre (http://pelda.hu ->
                    # https://www.pelda.hu): enélkül az "azonos domain" szűrő
                    # az oldal összes hivatkozását kidobná.
                    crawl.hosts.add(host_key(page.url))
                    visited.add(urldefrag(page.url).url)
                    crawl.queued.add(urldefrag(page.url).url)
                self.on_log(f"Átvizsgálás (mélység {depth}): {url} - "
                            f"{len(page.links)} hivatkozás")
                self._sort_links(page.links, page.base, depth, crawl)
            except RobotsUnavailable as exc:
                self.on_log(str(exc))
                break
            except Cancelled:
                break
            except Exception as exc:   # egyetlen hibás lap ne vigye el az addigi találatokat
                self.on_log(f"Váratlan hiba, a lap kimarad ({url}): "
                            f"{type(exc).__name__}: {brief(exc)}")

        if len(visited) >= self.cfg.max_pages:
            self.on_log(f"Elértük az oldalkorlátot ({self.cfg.max_pages}).")
        for reason in dict.fromkeys(crawl.skipped.values()):
            urls = [url for url, why in crawl.skipped.items() if why == reason]
            self.on_log(f"Kimaradt {len(urls)} hivatkozás, mert {reason} (pl. {urls[0]!r}).")
        note(f"Átvizsgálás vége: {len(result.pages)} lap, {len(result.files)} fájl, "
             f"{len(visited)} megnyitott cím")
        return result

    def _sort_links(self, links: list[str], base: str, depth: int,
                    crawl: Scanner._Crawl) -> None:
        """A hivatkozásokat vagy bejárandó lapnak, vagy letölthető fájlnak sorolja be.

        A már ismert címeket a robots.txt-től sem kérdezzük meg újra, és a sorba
        sem tesszük be másodszor. Egy tipikus oldalon a menü és a lábléc minden
        lapon szerepel, tehát ugyanaz a néhány száz cím jön vissza laponként:
        enélkül a sor ezekkel telik meg (memória), és mindegyikre lefut a
        robots-illesztés is.
        """
        for full in self._absolute_links(links, base, crawl.hosts):
            # Lapnak látszik és van még mélység -> bejárjuk. A mélységhatáron
            # túl viszont fájlként vesszük fel, hogy ne vesszen el a találat.
            # Ami már bejárandó (vagy bejárt) lap, az nem kerülhet a fájlok közé is.
            lap = self._looks_like_page(full) and depth < self.cfg.depth
            if full in crawl.queued or full in crawl.seen_files or full in crawl.skipped:
                continue
            if not is_valid_url(full):
                crawl.skipped[full] = "hibás a címük"
                continue
            if not self._allowed(full):
                crawl.skipped[full] = "a robots.txt tiltja őket"
                continue
            if lap:
                crawl.queued.add(full)
                crawl.todo.append((full, depth + 1))
            else:
                crawl.seen_files.add(full)
                crawl.result.files.append(full)


# --------------------------------------------------------------------------- #
#  Letöltendő elem és állapottár
# --------------------------------------------------------------------------- #

@dataclass(slots=True)
class Item:
    """Egy letöltendő fájl. A slots miatt tízezer elemnél is kicsi a memóriaigény."""

    url: str
    path: str                       # célkönyvtárhoz képesti relatív út
    total: int = 0
    done: int = 0
    status: str = Status.PENDING
    validator: str | None = None    # ETag vagy Last-Modified az If-Range-hez
    error: str = ""
    resumable: bool = True          # hamis, ha a szerver nem folytatható választ ad
    selected: bool = True           # a felületen kipipálva -> letöltendő
    label: str = ""                 # kiterjesztés-címke a szűréshez
    force: bool = False             # a felhasználó kérte a felülírást (nem mentjük el)
    fresh: bool = False             # ebben a munkamenetben készült el (nem mentjük el)

    @property
    def percent(self) -> float:
        return self.done * 100 / self.total if self.total else 0.0

    def as_dict(self) -> dict[str, object]:
        return {"url": self.url, "path": self.path, "total": self.total,
                "done": self.done, "status": str(self.status),
                "validator": self.validator, "error": self.error,
                "resumable": self.resumable, "selected": self.selected,
                "label": self.label}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Item:      # a JSON-ból bármi jöhet
        # A régi, Windowson mentett állapotfájlban "\\" az elválasztó. Máshol ez
        # nem útvonal, hanem egyetlen, visszaperjeles fájlnév lenne, tehát a
        # meglévő fájlok "eltűnnének", és a program létre is hozná a furcsa nevű
        # másolatukat. A fájlnevekben a "\\" amúgy is tiltott (lásd safe_component).
        #
        # A szöveges mezők típusát is igazoljuk: egy számként mentett címke vagy
        # validátor később, a szűrésnél vagy a kérés fejlécében szállna el.
        url = raw["url"]
        if not isinstance(url, str) or not url:
            raise ValueError("érvénytelen cím")
        url.encode()              # kódolhatatlan jelre ez is ValueError
        validator = raw.get("validator")
        return cls(url=url, path=str(raw["path"]).replace("\\", "/"),
                   total=max(0, int(raw.get("total", 0))),
                   done=max(0, int(raw.get("done", 0))),
                   status=known_status(raw.get("status", Status.PENDING)),
                   validator=validator if isinstance(validator, str) and validator else None,
                   error=str(raw.get("error") or ""),
                   resumable=bool(raw.get("resumable", True)),
                   selected=bool(raw.get("selected", True)),
                   label=str(raw.get("label") or ""))


def is_safe_relpath(path: str) -> bool:
    """A célkönyvtáron belül marad-e az állapotfájlból olvasott útvonal?

    Az állapotfájl a célmappában utazik (más gépről is jöhet), tehát nem
    feltétlenül mi írtuk. Egy abszolút út vagy egy ".." elem a ``outdir / path``
    összefűzésnél a célkönyvtáron *kívülre* mutatna, és a letöltés ott írna
    felül egy fájlt. Windowson a meghajtóbetűs ("C:x") alak is idetartozik.
    A nulla vagy kódolhatatlan jelet tartalmazó utat a rendszer el sem fogadja.
    """
    try:
        path.encode()
    except UnicodeEncodeError:
        return False
    posix = PurePosixPath(path)
    return (bool(posix.parts) and not posix.is_absolute()
            and ".." not in posix.parts and not PureWindowsPath(path).drive
            and "\0" not in path
            and posix.parts != (STATE_FILE,))


class StateStore:
    """Az állapot lemezre mentése atomi módon, késleltetve (csak ha változott)."""

    def __init__(self, outdir: Path) -> None:
        self.outdir = outdir
        self.path = outdir / STATE_FILE
        self._dirty = False
        self._lock = threading.Lock()

    def mark_dirty(self) -> None:
        self._dirty = True

    def clear(self) -> None:
        """Az állapotfájl törlése. A legközelebbi mentés újra létrehozza."""
        with self._lock:
            with suppress(OSError):
                self.path.unlink(missing_ok=True)
            self._dirty = False

    def load(self) -> dict[str, Item]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return {}
        if not isinstance(raw, dict):
            return {}
        # Az újabb formátumot is megpróbáljuk beolvasni - a mezők bővülése nem
        # tesz kárt, az ismeretlenek kimaradnak -, de szólunk róla, mert egy
        # régebbi programpéldány adatvesztést okozhat a visszaírással.
        version = raw.get("version", STATE_VERSION)
        if isinstance(version, int) and version > STATE_VERSION:
            log.warning("Az állapotfájl újabb formátumú (%s > %s): %s",
                        version, STATE_VERSION, self.path)
        entries = raw.get("items", raw)
        if not isinstance(entries, dict):
            return {}
        items: dict[str, Item] = {}
        for key, value in entries.items():
            if not isinstance(value, dict):
                continue
            try:
                value.setdefault("url", key)
                items[value["url"]] = Item.from_dict(value)
            except (KeyError, TypeError, ValueError, OverflowError):   # az utóbbi: Infinity
                continue
        return items

    def save(self, items: dict[str, Item], force: bool = False) -> None:
        with self._lock:
            if not (self._dirty or force):
                return
            # A jelzést a pillanatkép ELŐTT töröljük. Fordított sorrendben az
            # írás alatt érkező változás jelzése elveszett volna: a mentés a
            # végén "tisztának" nyilvánította az állapotot, holott a változás
            # már nem került bele.
            self._dirty = False
            # A pillanatkép egyetlen C-szintű művelet, tehát oszthatatlan:
            # enélkül egy párhuzamos bővítés (átvizsgálás letöltés közben)
            # "dictionary changed size during iteration" hibával szakítaná
            # félbe a mentést.
            pillanatkep = list(items.values())
            try:
                self.outdir.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                self._write(tmp, pillanatkep)
                atomic_replace(tmp, self.path)      # atomi csere, Windowson újrapróbálva
            except OSError as exc:
                self._dirty = True                  # a következő kör újrapróbálja
                log.warning("Állapot mentése sikertelen: %s", exc)

    @staticmethod
    def _write(tmp: Path, pillanatkep: list[Item]) -> None:
        """A pillanatkép kiírása adagokban, óriás közbenső sztring nélkül.

        A ``json.dumps`` az egész szótárat egyetlen sztringgé fűzte, a
        ``write_text`` pedig még egyszer, bájtokká: húszezer elemnél ez ~22 MB
        pillanatnyi memória egy 4,5 MB-os fájlhoz - épp egy nagy listánál, ahol a
        legkevésbé fér el. Ezresével írva a memóriaigény a lista méretétől
        független marad, és a sebesség sem sérül: az elemenkénti ``json.dump``
        (fájlba, darabonként) kétszer lassabb volt, mint egy nagyobb adag
        egyszerre sztringgé alakítása.
        """
        saved_at = json.dumps(time.strftime("%Y-%m-%dT%H:%M:%S"))
        # A kódolhatatlan jel (magányos helyettesítő) JSON-jelölésként kerül a fájlba.
        with tmp.open("w", encoding="utf-8", errors="backslashreplace",
                      buffering=FILE_BUFFER, newline="\n") as fh:
            fh.write(f'{{"version":{STATE_VERSION},"saved_at":{saved_at},"items":{{')
            for start in range(0, len(pillanatkep), STATE_BATCH):
                adag = {item.url: item.as_dict()
                        for item in pillanatkep[start:start + STATE_BATCH]}
                szoveg = json.dumps(adag, ensure_ascii=False, separators=(",", ":"))
                fh.write(szoveg[1:-1] if start == 0 else f",{szoveg[1:-1]}")  # a {} nélkül
            fh.write("}}")


# --------------------------------------------------------------------------- #
#  Letöltéskezelő
# --------------------------------------------------------------------------- #

@dataclass(slots=True)
class Totals:
    """Folyamatosan karbantartott összesítő - nem kell végigjárni a listát."""

    files: int = 0
    done_files: int = 0
    bytes_total: int = 0
    bytes_done: int = 0


class DownloadManager:
    """Többszálú, folytatható letöltés. GUI-független, parancssorból is használható."""

    def __init__(self, outdir: Path, threads: int = 4,
                 on_event: Callable[[str, object], None] | None = None,
                 client: httpx.Client | None = None,
                 existing: str = Existing.VERIFY) -> None:
        # Abszolút úttal dolgozunk: a Windows úthossz-korlátját (fit_path) a
        # teljes útra kell számolni, nem a parancssorban megadott "./le"-re.
        self.outdir = Path(outdir).expanduser().absolute()
        self.threads = max(1, min(threads, MAX_THREADS))
        self.existing = existing
        self.on_event = on_event or (lambda kind, payload: None)
        self.items: dict[str, Item] = {}
        self.totals = Totals()
        self.store = StateStore(self.outdir)
        self._client = client
        self._owns_client = client is None
        self._client_lock = threading.Lock()   # az első használatkor több szál is kérheti
        self._lock = threading.Lock()          # a lista és a munkasor szerkezete
        self._totals_lock = threading.Lock()   # csak a könyvelés: adagonként hívjuk
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._resume.set()
        self._worker: threading.Thread | None = None
        self._busy = False                # fut-e letöltés (lásd running)
        self._todo: deque[Item] = deque()
        self._pool: list[threading.Thread] = []
        self._active = 0                  # épp élő munkásszálak száma
        self._used_paths: set[str] = set()   # kiosztott fájlnevek, kisbetűvel
        self._used_dirs: set[str] = set()    # és az azokhoz kellő mappák
        self._made_dirs: set[Path] = set()   # amit már létrehoztunk (lásd _ensure_dir)
        self._speed = 0.0                 # bájt/mp, exponenciálisan simítva
        self._speed_mark = (time.monotonic(), 0)
        note(f"Célkönyvtár: {self.outdir} ({self.threads} szál, "
             f"meglévő fájl: {self.existing})")

    # -- életciklus -------------------------------------------------------
    @property
    def client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None:
                self._client = make_client(self.threads)
            return self._client

    def close(self) -> None:
        self.stop()
        if self._worker and self._worker.is_alive():
            self._worker.join(timeout=10)
        self.store.save(self.items, force=True)
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None

    # -- állapot ----------------------------------------------------------
    def load_state(self) -> None:
        """Korábbi állapot betöltése; a lemez tartalma a mérvadó.

        Futó letöltés közben nem használható: a munkásszálak a régi elemeket írnák
        tovább, a lista és az összesítő pedig már az újakat mutatná.
        """
        if self.running:
            raise RuntimeError("Előbb állítsd le a letöltést.")
        self.items = self.store.load()
        # Egyetlen végigjárás: a névütközés-nyilvántartás és a lemez állapota is
        # itt készül el. Húszezer elemnél a két külön ciklus fölösleges kör volt.
        self._used_paths, self._used_dirs = set(), set()
        unsafe: list[Item] = []
        for item in self.items.values():
            if not is_safe_relpath(item.path):
                unsafe.append(item)
                continue
            self._reserve(item.path)
            self._sync_with_disk(item)
        for item in unsafe:                  # ritka eset: a címből új utat képzünk
            log.warning("Az állapotfájl célkönyvtáron kívüli utat tartalmaz, "
                        "újraképezve: %s", item.path)
            item.path = self._unique_path(item.url)
            self._sync_with_disk(item)
            self.store.mark_dirty()
        self.recount()
        self.on_event("reset", list(self.items.values()))

    def _sync_with_disk(self, item: Item) -> None:
        """Az elem állapota a lemez alapján (betöltéskor; a könyvelés utána jön)."""
        dest = self.outdir / item.path
        size = disk_size(dest)
        if size is not None:
            item.done = size
            # Csak akkor kész, ha a méret igazoltan egyezik a szerverivel.
            # Egyébként ellenőrzésre vár - így a máshonnan odakerült csonka
            # fájl nem csúszik át késznek.
            if item.total == item.done and item.total:
                item.status = Status.DONE
                # A pipa is lekerül róla: amit már letöltöttünk, azt nem
                # akarjuk véletlenül felülírni a következő indításnál.
                item.selected = False
            else:
                item.status = Status.CHECK
            return
        part = disk_size(dest.with_name(dest.name + ".part"))
        if part is not None:
            item.done, item.status = part, Status.PAUSED
        else:
            item.done, item.status = 0, Status.PENDING

    def snapshot(self) -> list[Item]:
        """A lista pillanatképe, bejáráshoz.

        A ``list(...)`` egyetlen C-szintű művelet, tehát oszthatatlan. Enélkül a
        lista bejárása "dictionary changed size during iteration" hibával
        elszállt, ha közben egy másik szál bővített - és épp ez történik, amikor
        egy futó ellenőrzés mellett új átvizsgálás indul.
        """
        return list(self.items.values())

    def recount(self) -> None:
        """Az összesítő teljes újraszámolása a kipipált elemekből.

        A könyvelést egyébként a ``_select`` és a ``_set_*`` függvények tartják
        naprakészen elemenként; ez a teljes végigjárás csak a lista cseréje után
        kell (betöltés), vagy ha kívülről nyúltak az elemekhez.
        """
        totals = Totals()
        for item in self.snapshot():
            if not item.selected:
                continue
            totals.files += 1
            totals.bytes_total += item.total
            totals.bytes_done += item.done
            totals.done_files += item.status == Status.DONE
        with self._totals_lock:
            self.totals = totals

    def _unique_path(self, url: str) -> str:
        """Ütköző fájlnevek feloldása (két URL ugyanarra az útra képződne).

        Az ütközést kis- és nagybetűre érzéketlenül vizsgáljuk, mert a Windows
        fájlrendszere sem tesz köztük különbséget: az ``A.PDF`` és az ``a.pdf``
        ott ugyanaz a fájl lenne. Ütközés az is, ha ugyanazon a néven fájl és mappa
        is kellene (``/docs`` és ``/docs/a.pdf``).
        """
        rel = fit_path(self.outdir, self._free_dirs(url_to_relpath(url)))
        # Mindig "/" az elválasztó, Windowson is: így a célmappa a benne lévő
        # állapotfájllal együtt átvihető másik rendszerre. A Windows a "/"-t
        # ugyanúgy elfogadja útvonal-elválasztónak, mint a visszaperjelet.
        key = rel.as_posix()
        if self._is_taken(key):
            key = fit_path(self.outdir, rel.with_name(
                f"{rel.stem}_{_short_hash(url)}{rel.suffix}")).as_posix()
        self._reserve(key)
        return key

    def _is_taken(self, key: str) -> bool:
        """Foglalt-e a név: fájlé, mappáé vagy egy másik fájl ``.part`` darabjáé."""
        key = key.casefold()
        return (key in self._used_paths or key in self._used_dirs
                or f"{key}.part" in self._used_paths
                or key.removesuffix(".part") in self._used_paths)

    def _reserve(self, key: str) -> None:
        """Egy fájlnév és a szülőmappái foglaltként megjegyezve."""
        key = key.casefold()
        self._used_paths.add(key)
        parent = key.rpartition("/")[0]
        while parent and parent not in self._used_dirs:   # az ismert mappa szülei is ismertek
            self._used_dirs.add(parent)
            parent = parent.rpartition("/")[0]

    def _free_dirs(self, rel: Path) -> Path:
        """Ha egy szülőmappa nevén már fájl van, a mappa kap megkülönböztető jelet.

        A jel a mappa útjából képződik, így az oda tartozó összes fájl egy helyre kerül.
        """
        if rel.parent.as_posix().casefold() in self._used_dirs:
            return rel                       # a gyakori eset: a mappa már bevált
        parent = Path()
        for name in rel.parts[:-1]:
            here = parent / name
            taken = here.as_posix().casefold() in self._used_paths
            parent = parent / f"{name}_{_short_hash(here.as_posix())}" if taken else here
        return parent / rel.name

    def add_urls(self, urls: Iterable[str], *, labels: dict[str, str] | None = None,
                 selected: bool = True) -> int:
        """Új címek felvétele. A labels a kiterjesztés-címkéket adja meg URL-enként."""
        added: list[Item] = []
        cimkek = labels or {}          # a cikluson kívül: ne épüljön újra elemenként
        with self._lock:
            for url in urls:
                if url in self.items:
                    continue
                item = Item(url=url, path=self._unique_path(url), selected=selected,
                            label=cimkek.get(url) or ext_label(url))
                self.items[url] = item
                added.append(item)
        if added:
            if selected:               # az új elem mérete még nulla, elég a darabszám
                with self._totals_lock:
                    self.totals.files += len(added)
            self.store.mark_dirty()
            self.store.save(self.items)
            self.on_event("added", added)
        return len(added)

    def pending(self) -> list[Item]:
        """A letöltésre váró, kipipált elemek."""
        return [i for i in self.snapshot() if i.selected and i.status != Status.DONE]

    def set_selected(self, urls: Iterable[str], value: bool) -> None:
        """Elemek ki- vagy bepipálása; az összesítő azonnal követi.

        Az összesítőt elemenként igazítjuk, nem a teljes lista újraszámolásával:
        húszezer elemnél egyetlen sor átpipálása így 3,5 ms helyett néhány
        mikroszekundum, és a felület sem akad meg a kattintgatáson.
        """
        with self._totals_lock:        # egyszer, nem elemenként
            for url in urls:
                item = self.items.get(url)
                if item is not None:
                    self._select(item, value)
                    if value:          # kifejezett kérés: az Indítás rákérdezhet
                        item.fresh = False
        self.store.mark_dirty()

    # -- vezérlés ---------------------------------------------------------
    @property
    def running(self) -> bool:
        """Fut-e letöltés. A "finished" esemény kiküldésekor már hamis.

        A szál életjele ehhez nem elég: az esemény után még él egy pillanatig, és
        ha a felület épp ekkor kérdezi meg, a zárszöveg helyére a haladás kerülne,
        egy azonnali újraindítás pedig nem indítana semmit.
        """
        return self._busy

    @property
    def paused(self) -> bool:
        return not self._resume.is_set()

    def start(self) -> bool:
        if self.running:
            self._resume.set()
            return False
        self._stop.clear()
        self._resume.set()
        self._busy = True
        self._worker = threading.Thread(target=self._run, name="downloader", daemon=True)
        self._worker.start()
        return True

    def pause(self, value: bool = True) -> None:
        self._resume.clear() if value else self._resume.set()

    def stop(self) -> None:
        self._stop.set()
        self._resume.set()          # a szüneten várakozó szálakat is elengedjük

    def _gate(self) -> None:
        """Szünet/leállítás ellenőrzése - letöltési cikluson belül hívjuk."""
        if self._stop.is_set():
            raise Cancelled
        while not self._resume.wait(0.2):
            if self._stop.is_set():
                raise Cancelled
        if self._stop.is_set():
            raise Cancelled

    def _sleep(self, seconds: float) -> None:
        """Megszakítható várakozás (újrapróbálkozás előtt)."""
        if self._stop.wait(seconds):
            raise Cancelled

    # -- fő ciklus --------------------------------------------------------
    def set_threads(self, count: int) -> None:
        """A párhuzamos szálak száma menet közben is állítható.

        Növeléskor azonnal indulnak az új munkásszálak; csökkentéskor a fölös
        szálak a *folyamatban lévő* fájljukat még befejezik, és csak utána
        vonulnak vissza, hogy egyetlen letöltött bájt se vesszen kárba.
        """
        count = max(1, min(count, MAX_THREADS))
        if count == self.threads:
            return
        previous, self.threads = self.threads, count
        if self.running:
            direction = "növelve" if count > previous else "csökkentve"
            self.on_event("log", f"Szálak száma {direction}: {previous} -> {count}")

    def _scale_workers(self) -> list[threading.Thread]:
        """A hiányzó munkásszálak létrehozása; a zárat nem tartjuk indítás közben."""
        fresh: list[threading.Thread] = []
        with self._lock:
            self._pool = [t for t in self._pool if t.is_alive()]
            missing = min(self.threads - self._active, len(self._todo))
            for _ in range(max(0, missing)):
                self._active += 1
                worker = threading.Thread(target=self._worker_loop, name="dl", daemon=True)
                self._pool.append(worker)
                fresh.append(worker)
        for worker in fresh:
            worker.start()
        return fresh

    def _worker_loop(self) -> None:
        """Egy munkásszál: sorra veszi a hátralévő fájlokat, amíg van dolga."""
        while (item := self._next_item()) is not None:
            try:
                self._download(item)
            except Exception as exc:     # pl. lezárt kimenet a naplósor kiírásakor
                log.warning("Váratlan hiba (%s): %s", item.path, brief(exc))

    def _next_item(self) -> Item | None:
        """A sor következő eleme; None, ha a szálnak vissza kell vonulnia."""
        with self._lock:
            while (self._todo and not self._stop.is_set()
                   and self._active <= self.threads):      # időközben csökkenhet a szálszám
                item = self._todo.popleft()
                if item.selected:                  # várakozás közben kivehették a pipáját
                    return item
            self._active -= 1
            return None

    def _run(self) -> None:
        try:
            with self._lock:
                self._todo = deque(self.pending())
                self._pool = []
                self._active = 0
                pending = len(self._todo)
                self._made_dirs.clear()            # a lemezről közben törölhettek mappát
            if not pending:
                self.on_event("log", "Nincs letöltendő fájl.")
                return
            self.on_event("log", f"{pending} fájl letöltése {self.threads} szálon...")
            self._speed_mark = (time.monotonic(), self.totals.bytes_done)
            threading.Thread(target=self._autosave, daemon=True).start()
            while not self._stop.is_set():
                self._scale_workers()
                with self._lock:
                    finished = not self._todo and self._active == 0
                if finished or self._stop.wait(SUPERVISOR_TICK):
                    break
            # A futó fájlok befejezése vagy leállása. Időkorlát nélkül: egy itt hagyott
            # szál a következő indításnál ugyanabba a .part fájlba írna, mint az új. A
            # várakozást a HTTP-kliens saját időkorlátai úgyis lezárják.
            for worker in list(self._pool):
                worker.join()
        finally:
            self.store.save(self.items, force=True)
            self._busy = False
            self.on_event("finished", None)

    def _autosave_interval(self) -> float:
        """A mentés üteme a lista méretéhez igazodik.

        Húszezer elemnél egy mentés ~200 ms processzoridő és ~4,5 MB írás; ezt
        három másodpercenként megismételni pazarlás. Kevesebb mentéssel sem vész
        el letöltött bájt: a haladást a ``.part`` fájlok hordozzák, a méretüket a
        következő indulás úgyis a lemezről olvassa vissza.
        """
        return min(AUTOSAVE_MAX_SECONDS,
                   AUTOSAVE_SECONDS + len(self.items) * AUTOSAVE_PER_ITEM)

    def _autosave(self) -> None:
        while self.running:
            if self._stop.wait(self._autosave_interval()):
                break
            try:
                self.store.save(self.items)
            except Exception as exc:      # a mentő szál soha ne haljon el némán
                log.warning("Automatikus állapotmentés sikertelen: %s", exc)

    # -- egy fájl ---------------------------------------------------------
    def _remote_size(self, url: str) -> int | None:
        """A fájl mérete a szerveren, HEAD kéréssel. None, ha nem deríthető ki."""
        try:
            resp = self.client.head(url, headers={"Accept-Encoding": "identity"}, timeout=15.0)
        except (httpx.HTTPError, httpx.InvalidURL):
            return None
        if resp.status_code not in HTTP_CONTENT:
            return None
        encoding = resp.headers.get("content-encoding", "")
        if encoding.lower() not in ("", "identity") and not stored_compressed(url, encoding):
            return None                       # tömörített válasz: a hossz nem összevethető
        length = resp.headers.get("content-length", "")
        # A HEAD-re küldött nulla legtöbbször nem üres fájlt jelent, csak azt, hogy a
        # kiszolgáló a törzs nélküli válasz hosszát írta oda.
        return int(length) or None if length.isdecimal() else None

    def is_intact(self, item: Item) -> bool:
        """Megvan-e már a fájl épen. Csak akkor kérdezi meg a szervert, ha muszáj.

        Nem módosít státuszt: a hívó dönti el, mit kezd az eredménnyel.
        """
        size = disk_size(self.outdir / item.path)
        if size is None:                  # nincs meg a fájl
            return False
        if item.total and size == item.total:
            return True                       # a hossz már igazolt
        remote = self._remote_size(item.url)
        if remote is None:                    # most nem ellenőrizhető
            return self._trust_unverified(item, size)
        if remote == size:
            self._set_total(item, remote)
            return True
        return False

    def _trust_unverified(self, item: Item, size: int) -> bool:
        """Elfogadható-e a meglévő fájl, ha a szerver nem mond méretet.

        Ha a méret korábbról ismert, és nem egyezik, a fájl csonka vagy régi; ha
        nem ismert, nincs mihez mérni: épnek vesszük, nem piszkáljuk.
        """
        if item.total and item.total != size:
            return False
        self._set_total(item, size)
        return True

    def classify_existing(self, items: Iterable[Item],
                          on_each: Callable[[Item, bool], None] | None = None,
                          stop: threading.Event | None = None) -> int:
        """A meglévő fájlok épségének párhuzamos ellenőrzése. Az épek számát adja vissza.

        A "Meglévő fájl" beállítást követi: kihagyásnál mindet elfogadja (a szervert
        meg sem kérdezi), újratöltésnél egyiket sem.

        Csak azokat nézi, amelyek tényleg ott vannak a lemezen, így a hálózatot
        egyáltalán nem terheli, ha még semmi sincs letöltve. A ``stop`` jelzésre
        a hátralévő fájlokat már meg sem kérdezi: a felület "Átvizsgálás
        megszakítása" gombja így tényleg az egész sort leállítja, nem csak a
        bejárást. Az így kimaradókról az ``on_each`` nem kap ítéletet: attól, hogy
        nem néztük meg, egy fájl még nem sérült.
        """
        present: list[Item] = []
        for item in items:
            if disk_size(self.outdir / item.path) is not None:
                present.append(item)
            else:
                self.reset_missing(item)
        if not present:
            return 0

        def one(item: Item) -> bool | None:
            if stop is not None and stop.is_set():
                return None
            if self.existing in (Existing.SKIP, Existing.REDOWNLOAD):
                return self.existing == Existing.SKIP
            return self.is_intact(item)

        workers = min(self.threads, len(present))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="check") as pool:
            verdicts = list(pool.map(one, present))
        if on_each is not None:
            for item, verdict in zip(present, verdicts, strict=True):
                if verdict is not None:
                    on_each(item, verdict)
        return sum(verdict is True for verdict in verdicts)

    def reset_missing(self, item: Item) -> bool:
        """Igaz, ha a késznek tudott fájl eltűnt a lemezről: ismét letöltendő.

        Menet közben is törölhetik vagy áthelyezhetik; enélkül a listában "kész"
        maradna, és az Indítás egy nem létező fájl felülírására kérdezne rá.
        """
        if (item.status not in (Status.DONE, Status.CHECK)
                or disk_size(self.outdir / item.path) is not None):
            return False
        self._set_status(item, Status.PENDING)
        self._set_done(item, 0)
        item.fresh = False
        self.store.mark_dirty()
        self._emit(item)
        return True

    def reset_state(self) -> None:
        """A letöltési állapot elfelejtése: a lista kiürül, az állapotfájl törlődik.

        A már letöltött fájlokhoz és a félkész ``.part`` darabokhoz nem nyúl: azok a
        lemezen maradnak, és egy újabb átvizsgálás után ismét felismerhetők. Futó
        letöltés közben nem használható, mert a munkásszálak alól tűnne el a lista.
        """
        if self.running:
            raise RuntimeError("Előbb állítsd le a letöltést.")
        with self._lock:
            self.items.clear()
            self._used_paths.clear()
            self._used_dirs.clear()
            self._made_dirs.clear()
            self._todo.clear()
        with self._totals_lock:
            self.totals = Totals()
        self.store.clear()
        self.on_event("reset", [])

    def fetch_sizes(self, items: Iterable[Item],
                    on_each: Callable[[Item], None] | None = None,
                    stop: threading.Event | None = None) -> int:
        """A még ismeretlen fájlméretek lekérdezése. A megtaláltak számát adja vissza.

        Az átvizsgálás csak címeket gyűjt: a méret a kiszolgálótól kell, fájlonként
        egy HEAD kéréssel. Ezért külön, megszakítható lépés, és csak azokra fut,
        amelyeknél még nem tudjuk a méretet (a letöltött vagy ellenőrzött fájloknál
        már megvan).
        """
        unknown = [item for item in items if not item.total]
        if not unknown:
            return 0

        def one(item: Item) -> bool:
            if stop is not None and stop.is_set():
                return False
            size = self._remote_size(item.url)
            if not size:
                return False
            self._set_total(item, size)
            if on_each is not None:
                on_each(item)
            return True

        workers = min(self.threads, len(unknown))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="size") as pool:
            return sum(pool.map(one, unknown))

    def mark_intact(self, item: Item) -> None:
        """Ép, meglévő fájl: késznek jelöljük és levesszük a pipát."""
        size = disk_size(self.outdir / item.path)
        self._set_done(item, item.done if size is None else size)
        if self.existing != Existing.SKIP:    # kihagyásnál a méretet semmi sem igazolta
            self._set_total(item, item.total or item.done)
        self._set_status(item, Status.DONE)
        self._set_selected(item, False)
        item.force = False
        self.store.mark_dirty()

    def mark_broken(self, item: Item) -> None:
        """Hiányzó vagy sérült fájl: kipipálva, elölről töltendő.

        A felület az ellenőrzés eredményéből hívja; azért itt van, mert a
        könyvelést csak innen lehet elcsúszás nélkül karbantartani.
        """
        self._set_status(item, Status.PENDING)
        self._set_done(item, 0)
        self._set_selected(item, True)
        self.store.mark_dirty()

    def mark_for_redownload(self, item: Item) -> None:
        """A felhasználó a felülírást kérte: a meglévő fájl is újratöltendő.

        Ugyanaz, mint a sérült fájl, egy különbséggel: a ``force`` jelzi, hogy a
        felülírásra igent mondtak, tehát a meglévő fájl mérete se szóljon közbe.
        """
        self.mark_broken(item)
        item.force = True

    def _accept_existing(self, item: Item, size: int) -> bool:
        """Igaz, ha a már meglévő fájl elfogadható, és nem kell újratölteni."""
        if item.force or self.existing == Existing.REDOWNLOAD:
            return False
        if item.total and size == item.total:
            return True                       # mi töltöttük le, a hossz akkor egyezett
        if self.existing == Existing.SKIP:
            return True
        remote = self._remote_size(item.url)
        if remote is None and self._trust_unverified(item, size):
            return True
        if remote == size:
            self._set_total(item, remote)
            return True
        self.on_event("log", f"Eltérő méret ({human(size)} a lemezen, "
                             f"{human(remote or item.total)} a szerveren), "
                             f"újratöltés: {item.path}")
        return False

    def _ensure_dir(self, path: Path) -> None:
        """A célmappa létrehozása, mappánként egyszer.

        A ``mkdir(exist_ok=True)`` akkor is rendszerhívás, ha a mappa rég megvan:
        húszezer fájlnál húszezerszer kérdezzük meg ugyanazt, holott a mappák
        száma ennek töredéke. A halmaz kezelése szálbiztos (egyetlen ``add``,
        egyetlen ``in``), a legrosszabb eset egy fölösleges ``mkdir``.
        """
        if path not in self._made_dirs:
            path.mkdir(parents=True, exist_ok=True)
            self._made_dirs.add(path)

    def _download(self, item: Item) -> None:
        dest = self.outdir / item.path
        part = dest.with_name(dest.name + ".part")
        note(f"Letöltés: {item.url} -> {dest}")
        try:
            self._gate()
            self._ensure_dir(dest.parent)
            meglevo = disk_size(dest)
            if meglevo is not None and self._accept_existing(item, meglevo):
                self._finish(item, dest, meglevo)
                return
            # Újratöltésnél a régi fájl a helyén marad, amíg az új el nem készül, és a
            # korábbi .part is: ha közben más lett a fájl, azt az If-Range kiszűri.
            attempt, best = 0, disk_size(part) or 0
            while True:
                try:
                    self._attempt(item, dest, part)
                    return
                except Retryable as exc:
                    # Akadozó kapcsolatnál, amíg minden próbálkozás előrébb jut, a
                    # számláló újraindul: a korlát az elakadásra való, nem a fájl méretére.
                    size = disk_size(part) or 0
                    attempt = 1 if size > best else attempt + 1
                    best = max(best, size)
                    if attempt >= MAX_RETRIES:
                        raise
                    delay = exc.wait if exc.wait is not None else min(2 ** attempt, 15)
                    self.on_event("log", f"Újrapróbálkozás {attempt}/{MAX_RETRIES - 1} "
                                         f"{delay:g}s múlva ({item.path}): {exc}")
                    self._sleep(delay)
        except Cancelled:
            self._set_status(item, Status.PAUSED if self.paused else Status.STOPPED)
            self._emit(item)
        except Exception as exc:          # szándékosan széles: a hibát a felületen mutatjuk
            self._set_status(item, Status.ERROR)
            item.error = brief(exc) if isinstance(exc, (DownloadError, Retryable)) \
                else f"{type(exc).__name__}: {brief(exc)}"
            self._emit(item)
            self.on_event("log", f"Hiba ({item.path}): {item.error}")
        finally:
            self.store.mark_dirty()

    def _check_status(self, resp: httpx.Response, item: Item,
                      dest: Path, part: Path, done: int) -> bool:
        """Igaz, ha a fájl már ezzel a válasszal elkészült; egyébként hibát dob vagy folytat."""
        if resp.status_code == HTTP_RANGE_NOT_SATISFIABLE:   # nincs ilyen tartomány
            total = parse_content_range_total(resp.headers.get("content-range"))
            if done and total is not None and done == total:  # a .part valójában teljes
                atomic_replace(part, dest)
                self._finish(item, dest)
                return True
            part.unlink(missing_ok=True)
            raise Retryable("a szerveren megváltozott a fájl mérete")
        if resp.status_code in RETRY_STATUS:
            # A várakozást nem itt alusszuk ki, hanem a hívó újrapróbálkozásában:
            # így nem adódik hozzá a saját exponenciális szünet is (a kiszolgáló
            # kért 30 másodperce után jött még 2-4-8), és a naplóban is a valódi
            # várakozás jelenik meg.
            raise Retryable(f"HTTP {resp.status_code}", retry_after(resp))
        if resp.status_code not in HTTP_CONTENT:
            raise DownloadError(f"HTTP {resp.status_code} {resp.reason_phrase}")
        return False

    def _write_stream(self, resp: httpx.Response, item: Item, part: Path, mode: str,
                      raw: bool = False) -> None:
        """A válasz testének kiírása, közben szünet/leállítás figyelése.

        ``raw``: a tömörített bájtok érintetlenül kellenek (lásd ``stored_compressed``).
        """
        # A ciklus indulásától mérünk: nullától indítva az ELSŐ adag mindig
        # azonnali fsync-et váltott ki (a monotonic óra ekkor már bőven 5 fölött
        # jár), vagyis minden fájl elején volt egy fölösleges lemezre-írás.
        last_flush = time.monotonic()
        last_ui = 0.0                     # a felület viszont rögtön mutassa a kezdést
        with part.open(mode, buffering=FILE_BUFFER) as fh:
            # amint érkezik: így megszakításkor sem vész el a haladás
            for chunk in resp.iter_raw() if raw else resp.iter_bytes():
                self._gate()
                fh.write(chunk)
                self._set_done(item, item.done + len(chunk))
                now = time.monotonic()
                # ">=", nem ">": a Windows monotonic órája Python 3.12-ig
                # 15,6 ms-onként lép, tehát egy gyors fájlnál a különbség
                # végig pontosan 0,0 - a nullára állított FLUSH_SECONDS
                # ("minden darab után ürítsd") így sosem teljesült volna.
                if now - last_flush >= FLUSH_SECONDS:
                    last_flush = now
                    fh.flush()              # a Python pufferéből az operációs rendszerhez
                    os.fsync(fh.fileno())   # onnan a lemezre: áramszünet is túlélhető
                if now - last_ui > UI_ITEM_THROTTLE:
                    last_ui = now
                    self._emit(item)

    def _attempt(self, item: Item, dest: Path, part: Path) -> None:
        if not item.resumable:            # korábban kiderült: nem folytatható
            part.unlink(missing_ok=True)
        done = disk_size(part) or 0
        # Az "identity" kérése nélkül a szerver tömörítve küldene: ilyenkor a
        # letöltött bájtok száma nem egyezik a fájlmérettel, és a folytatás
        # bájteltolása értelmét vesztené.
        headers = {"Accept-Encoding": "identity"}
        if done:
            headers["Range"] = f"bytes={done}-"
            if item.validator and not item.validator.startswith("W/"):
                headers["If-Range"] = item.validator  # változott fájl -> teljes újratöltés

        # A kérés a "with" soránál megy ki, tehát a kapcsolódás hibája is itt jön elő.
        try:
            with self.client.stream("GET", item.url, headers=headers) as resp:
                if self._check_status(resp, item, dest, part, done):
                    return
                self._receive(resp, item, part, done)
        except (httpx.UnsupportedProtocol, httpx.TooManyRedirects, httpx.InvalidURL) as exc:
            raise DownloadError(brief(exc)) from exc
        except httpx.HTTPError as exc:      # nincs kapcsolat, vagy félbeszakadt
            if "CERTIFICATE_VERIFY_FAILED" in str(exc):   # ezen a várakozás sem segít
                raise DownloadError(brief(exc)) from exc
            raise Retryable(brief(exc)) from exc

        atomic_replace(part, dest)
        self._finish(item, dest)

    def _receive(self, resp: httpx.Response, item: Item, part: Path, done: int) -> None:
        """Egy válasz törzsének átvétele a ``.part`` fájlba, a folytatás eldöntésével."""
        raw = stored_compressed(item.url, resp.headers.get("content-encoding", ""))
        plan = plan_write(resp, done, raw)
        if plan is None:
            # Nem azt a tartományt kaptuk, amit kértünk: a .part nem
            # folytatható biztonságosan, a következő kísérlet elölről kezd.
            item.resumable = False
            raise Retryable("a kiszolgáló más tartományt küldött, mint amit kértünk")
        if not plan.restart and done and self._part_outdated(resp, item, part, plan.total):
            part.unlink(missing_ok=True)
            item.validator = None
            raise Retryable("a fájl megváltozott a szerveren, elölről kezdem", 0.0)
        if plan.restart and done:
            self.on_event("log", "A szerver nem folytatja a letöltést (nem támogatja, vagy "
                                 f"megváltozott a fájl), újratöltés: {item.path}")
        item.resumable = plan.resumable
        if plan.restart or not done or not item.validator:
            item.validator = pick_validator(resp.headers)   # folytatásnál marad az eredeti
        self._set_total(item, plan.total)
        self._set_done(item, plan.offset)
        self._set_status(item, Status.RUNNING)
        item.error = ""
        self._emit(item)

        self._write_stream(resp, item, part, plan.mode, raw)
        if plan.total and item.done != plan.total:
            raise Retryable(f"csonka válasz ({item.done}/{plan.total} bájt)")

    @staticmethod
    def _part_outdated(resp: httpx.Response, item: Item, part: Path, total: int) -> bool:
        """A fájl egy másik változatához tartozik-e a ``.part``, mint a kapott darab.

        Az ``If-Range`` ezt csak akkor szűri ki, ha van erős azonosítónk, és a
        kiszolgáló figyel is rá. Enélkül két változat darabjai állnának össze.
        """
        if item.total and total and total != item.total:
            return True
        if item.validator:
            return validator_changed(resp, item.validator)
        return newer_on_server(resp, part)

    def _finish(self, item: Item, dest: Path, kept: int | None = None) -> None:
        """Kész elem. A ``kept`` a meglévő, elfogadott fájl mérete; a most letöltöttnél
        üres, ilyenkor a lemezen lévő méret a fájl végleges mérete is."""
        size = disk_size(dest) if kept is None else kept
        if size is not None:
            if kept is None:
                self._set_total(item, size)
            self._set_done(item, size)
        self._set_status(item, Status.DONE)
        item.force = False
        item.fresh = True
        item.error = ""
        self.store.mark_dirty()
        self._emit(item)
        self.on_event("log", f"Kész: {item.path} ({human(item.done)})")

    # -- könyvelés --------------------------------------------------------
    #
    # Az összesítő CSAK a kipipált elemekre vonatkozik (ezt mutatja a felület),
    # és mindig különbségekből épül. Minden mező, amely beleszámít - selected,
    # total, done, status -, ezeken a függvényeken keresztül változik, különben
    # a könyvelés elcsúszik a valóságtól.
    def _book(self, item: Item, sign: int) -> None:
        """Egy elem teljes hozzájárulásának be- vagy kivezetése.

        A hívó tartja a ``_totals_lock``-ot.
        """
        totals = self.totals
        totals.files += sign
        totals.bytes_total += sign * item.total
        totals.bytes_done += sign * item.done
        if item.status == Status.DONE:
            totals.done_files += sign

    def _set_total(self, item: Item, total: int) -> None:
        """A fájl teljes mérete (0 = még nem tudjuk, ilyenkor nem írjuk felül)."""
        if total and total != item.total:
            with self._totals_lock:
                if item.selected:
                    self.totals.bytes_total += total - item.total
                item.total = total

    def _set_done(self, item: Item, value: int) -> None:
        """Az összesítő mindig az elemek különbségéből épül, így nem csúszhat el."""
        with self._totals_lock:
            if item.selected:
                self.totals.bytes_done += value - item.done
            item.done = value

    def _set_status(self, item: Item, status: str) -> None:
        """Státuszváltás a kész fájlok számlálójával együtt."""
        with self._totals_lock:
            if item.selected and status != item.status:
                self.totals.done_files += (status == Status.DONE) - (item.status == Status.DONE)
            item.status = status

    def _select(self, item: Item, value: bool) -> None:
        """Ki- vagy bepipálás. A hívó tartja a ``_totals_lock``-ot."""
        if item.selected != value:
            item.selected = value
            self._book(item, 1 if value else -1)

    def _set_selected(self, item: Item, value: bool) -> None:
        """Egyetlen elem pipája. Több elemhez a set_selected() a hatékonyabb."""
        with self._totals_lock:
            self._select(item, value)

    def speed(self) -> float:
        """Pillanatnyi sebesség (bájt/mp), exponenciális simítással."""
        now = time.monotonic()
        prev_t, prev_b = self._speed_mark
        elapsed = now - prev_t
        if elapsed < SPEED_WINDOW:
            return self._speed
        sample = max(0, self.totals.bytes_done - prev_b) / elapsed
        self._speed = sample if self._speed == 0 else self._speed * 0.7 + sample * 0.3
        self._speed_mark = (now, self.totals.bytes_done)
        return self._speed

    def eta(self) -> float | None:
        speed = self._speed
        remaining = self.totals.bytes_total - self.totals.bytes_done
        return remaining / speed if speed > 1 and remaining > 0 else None

    def _emit(self, item: Item) -> None:
        self.on_event("item", item)


# --------------------------------------------------------------------------- #
#  Grafikus felület
# --------------------------------------------------------------------------- #

def enable_dpi_awareness() -> None:
    """Windows 10/11 alatt élessé teszi a felületet a nagyított kijelzőkön.

    A Tk alapból nem DPI-tudatos, ezért a Windows nagyítja fel a képet, ami
    elmosódott szöveget ad. A hívásnak a Tk() létrehozása ELŐTT kell megtörténnie.
    """
    if sys.platform != "win32":
        return
    import ctypes  # noqa: PLC0415 - csak Windowson kell
    with suppress(Exception):                     # régi Windows: nincs shcore
        ctypes.windll.shcore.SetProcessDpiAwareness(1)   # PROCESS_SYSTEM_DPI_AWARE


def run_gui() -> int:                                   # pragma: no cover (GUI)
    """A grafikus felület indítása a külön modulból.

    A tkinter importja szándékosan itt történik: parancssori módban a program
    tkinter nélküli rendszeren (például csupasz szerveren) is elfut.
    """
    try:
        from letolto_gui import run_gui as start_gui  # noqa: PLC0415 - lusta import
    except ModuleNotFoundError as exc:                # hiányzó tkinter vagy letolto_gui.py
        raise SystemExit(
            "A grafikus felület nem indítható: hiányzik a tkinter vagy a letolto_gui.py.\n"
            f"Részletek: {exc}\n"
            "Parancssori mód: python letolto.py --no-gui -o <mappa> <URL>"
        ) from exc
    return start_gui()


# --------------------------------------------------------------------------- #
#  Parancssori mód
# --------------------------------------------------------------------------- #

def run_cli(args: argparse.Namespace) -> int:
    # Windowson a konzol kódlapja cp852/cp1250; fájlba irányított kimenetnél az
    # ékezetes vagy tipográfiai karakterek UnicodeEncodeError-t okoznának.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with suppress(ValueError, OSError):
                reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    outdir = Path(args.out).expanduser()
    wanted = parse_ext_filter(args.ext or "")
    client = make_client(args.threads)
    manager = DownloadManager(outdir, args.threads, on_event=_cli_event, client=client,
                              existing=args.meglevo)
    interrupted = False
    scan_ok = True
    try:
        manager.load_state()
        if args.url:
            scan_ok = _cli_scan(args, client, manager, wanted)
        manager.start()
        while manager.running:
            time.sleep(1)
            if not _on_terminal():         # fájlba irányítva csak a naplósorok kellenek
                continue
            totals = manager.totals
            print(f"\r{totals.done_files}/{totals.files} kész | "
                  f"{human(totals.bytes_done)}/{human(totals.bytes_total)} | "
                  f"{human(manager.speed())}/s   ", end="", flush=True)
    except KeyboardInterrupt:
        # Az átvizsgálás közben is ide jutunk: ilyenkor sincs nyomkövetés, és
        # a már betöltött vagy felvett állapot is lemezre kerül (close).
        interrupted = True
        print("\nMegszakítás... (később folytatható)")
        manager.stop()
    finally:
        manager.close()
        client.close()
    print()
    errors = [i for i in manager.snapshot() if i.status == Status.ERROR]
    for item in errors:
        log.error("HIBA %s - %s", item.path, item.error)
    if interrupted:
        return EXIT_INTERRUPTED
    return 1 if errors or not scan_ok else 0


EXIT_INTERRUPTED: Final = 130          # a shellek szokása: 128 + SIGINT


def _on_terminal() -> bool:
    return bool(sys.stdout is not None and sys.stdout.isatty())


def _cli_scan(args: argparse.Namespace, client: httpx.Client,
              manager: DownloadManager, wanted: set[str]) -> bool:
    """Parancssori átvizsgálás: a szűrőnek megfelelő találatok felvétele.

    Hamis, ha már a kezdőoldal sem volt elérhető: ezt a kilépési kódnak is jeleznie
    kell, különben egy ütemezett futtatás évekig "sikeres" maradna egy megszűnt címre.
    """
    cfg = ScanConfig(root=args.url, depth=args.depth,
                     same_host=not args.any_host, respect_robots=not args.ignore_robots,
                     stop_on_robots_error=args.robots_5xx_stop)
    found = Scanner(cfg, client, log.info, threading.Event()).run()
    groups = found.by_extension()
    chosen = choose_labels(groups, wanted, args.html)   # a kész csoportokból
    log.info("Talált kiterjesztések: %s", ", ".join(
        f"{name} ({len(urls)}){'' if name in chosen else ' [kihagyva]'}"
        for name, urls in groups.items()))
    labels = {url: name for name, urls in groups.items() for url in urls}
    picked = [url for name in chosen for url in groups[name]]
    manager.add_urls(picked, labels=labels)
    manager.set_selected(picked, True)     # amiről a felületen levették a pipát, az is kell
    if manager.existing == Existing.REDOWNLOAD:
        for url in picked:
            manager.mark_for_redownload(manager.items[url])
    waiting = sum(manager.items[url].status != Status.DONE for url in picked)
    log.info("Letöltendő fájlok: %d (már megvan: %d)", waiting, len(picked) - waiting)
    if found.failed:
        log.error("Az átvizsgálás nem járt eredménnyel, az oka fent olvasható: %s", args.url)
    return not found.failed


def _int_range(low: int, high: int) -> Callable[[str], int]:
    """argparse-típus: egész szám a megadott határok között."""
    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"egész szám kell: {text!r}") from None
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"{low} és {high} közötti szám kell: {value}")
        return value
    return parse


def _http_url(text: str) -> str:
    """argparse-típus: http(s) cím, ahogy a felület is megköveteli."""
    if not is_valid_url(text.strip()):
        raise argparse.ArgumentTypeError(
            f"http:// vagy https:// kezdetű, teljes cím kell: {text!r}")
    return text.strip()


def _cli_event(kind: str, payload: object) -> None:
    if kind == "log":
        note(str(payload))                   # ugyanez a sor a naplófájlba is
        # Terminálon a haladássort írjuk felül, ezért kell a sor eleje és a feltöltés. A
        # lezárt kimenet ("... | head -1") a letöltést nem állíthatja meg.
        with suppress(OSError, ValueError):
            print("\r" + str(payload).ljust(78) if _on_terminal() else str(payload), flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="letolto", description="Weboldal-fájlletöltő (folytatható, többszálú).")
    parser.add_argument("url", nargs="?", type=_http_url, help="a kiindulási oldal címe")
    parser.add_argument("-o", "--out", default=str(Path.home() / "letoltesek"),
                        help="célkönyvtár")
    parser.add_argument("-t", "--threads", type=_int_range(1, MAX_THREADS), default=4,
                        help=f"párhuzamos szálak száma (1-{MAX_THREADS})")
    parser.add_argument("-d", "--depth", type=_int_range(0, MAX_DEPTH), default=0,
                        help=f"bejárási mélység (0-{MAX_DEPTH})")
    parser.add_argument("-e", "--ext", default="",
                        help="kiterjesztések vesszővel, pl. pdf,zip (üresen: mind)")
    parser.add_argument("--html", action="store_true", help="a HTML lapok is töltődjenek le")
    parser.add_argument("--any-host", action="store_true", help="más domainek is")
    parser.add_argument("--ignore-robots", action="store_true", help="robots.txt figyelmen kívül")
    parser.add_argument("--robots-5xx-stop", action="store_true",
                        help="ha a robots.txt 5xx miatt elérhetetlen, álljon le az átvizsgálás")
    parser.add_argument("--meglevo", choices=[str(e) for e in Existing],
                        default=str(Existing.VERIFY),
                        help="mi történjék a már meglévő fájlokkal")
    parser.add_argument("--no-gui", action="store_true", help="parancssori futtatás")
    parser.add_argument("-V", "--version", action="version", version=f"letolto {__version__}")
    args = parser.parse_args(argv)
    cli = bool(args.no_gui or args.url)
    setup_file_log()
    note("-" * 70)
    note(f"PyLetolto {__version__} indul ({'parancssor' if cli else 'grafikus felület'}), "
         f"Python {sys.version.split()[0]}, {sys.platform}")
    try:
        return run_cli(args) if cli else run_gui()
    finally:
        note(f"PyLetolto {__version__} kilép")


if __name__ == "__main__":
    # A "python letolto.py" hívásnál ez a fájl __main__ néven fut. A felület
    # modulja viszont "letolto" néven importálja - enélkül a Python másodszor is
    # betöltené ezt a fájlt, és a felület más osztályokat és más beállításokat
    # látna, mint a mag. Ez a sor a kettőt ugyanarra a modulra köti.
    sys.modules.setdefault("letolto", sys.modules[__name__])
    raise SystemExit(main())
