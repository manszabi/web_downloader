"""A 2.2-es javitasok regresszios tesztjei (ablak nelkul).

A kiszolgalo itt szandekosan "rossz": szakado kapcsolat, menet kozben cserelt fajl,
gyenge azonosito, hibas HTML, hianyzo HEAD. Mindegyik pont egy olyan esetet ir le,
amelyben a 2.1 hibas eredmenyt adott, vagy feladta a letoltest:

1. letoltes: ujraprobalkozas, folytatas, valtozatok keveredese;
2. kezelo: utkozo nevek, eltunt fajlok, serult allapotfajl, kozben kivett pipa;
3. atvizsgalas: hibas cimek es jelolesek, kodolasok, ujraprobalas;
4. parancssor: kilepesi kod, ujratoltes, atiranyitott kimenet.
"""
import contextlib
import io
import json
import os
import shutil
import socket
import sys
import tarfile
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

_HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(_HERE), str(_HERE.parent)]
import httpx
import letolto
from letolto import (HTML_LABEL, STATE_FILE, DownloadManager, Existing, Item, LinkExtractor,
                     RobotsRules, ScanConfig, Scanner, Status, make_client, parse_ext_filter,
                     safe_component, url_to_relpath)

R = []


def check(name, ok, info=""):
    R.append(bool(ok))
    print(("[OK]   " if ok else "[HIBA] ") + name + (f"  -> {info}" if info else ""), flush=True)


TMP = Path(tempfile.gettempdir()) / "letolto_teszt_megbizhatosag"
shutil.rmtree(TMP, ignore_errors=True)
letolto.LOG_FILE = TMP / "naplo.log"            # a naplo se a valodi helyere menjen
DATUM = "Thu, 01 Jan 2026 00:00:00 GMT"
ADAT = os.urandom(400_000)


class H(BaseHTTPRequestHandler):
    """Utankent egy-egy fuggveny valaszol; a kereseket feljegyezzuk."""

    protocol_version = "HTTP/1.1"
    utak = {}
    keresek = []          # (metodus, ut, Range, If-Range)

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.head = self.command == "HEAD"
        H.keresek.append((self.command, self.path, self.headers.get("Range"),
                          self.headers.get("If-Range")))
        valaszol = H.utak.get(self.path.split("?")[0])
        if valaszol is None:
            return self.kuld(404)
        try:
            valaszol(self)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    do_HEAD = do_GET

    def kuld(self, kod, torzs=b"", **fejlec):
        self.send_response(kod)
        fejlec.setdefault("Content_Length", str(len(torzs)))
        for nev, ertek in fejlec.items():
            self.send_header(nev.replace("_", "-"), ertek)
        self.end_headers()
        if not self.head:
            self.wfile.write(torzs)


class Kiszolgalo(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, *a):                 # a szandekosan bontott kapcsolatok zaja
        pass


srv = Kiszolgalo(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_address[1]}"


def lap(html, ctype="text/html; charset=utf-8", kod=200):
    torzs = html if isinstance(html, bytes) else html.encode()
    return lambda h: h.kuld(kod, torzs, Content_Type=ctype)


def fajl(torzs, **fejlec):
    return lambda h: h.kuld(200, torzs, Content_Type="application/octet-stream", **fejlec)


def folytathato(adat, *, etag=None, lm=None, if_range=True, szunet=0.0, darab=None):
    """Range-et tudo fajl. ``adat``: hivhato, ami a pillanatnyi tartalmat adja.

    ``if_range``: figyel-e az If-Range fejlecre; ``darab``: ennyi bajt utan bont.
    """
    def valaszol(h):
        tartalom, jel = adat(), etag() if etag else None
        kert, felt = h.headers.get("Range"), h.headers.get("If-Range")
        if kert and felt is not None and if_range and (felt.startswith("W/")
                                                       or felt not in (jel, lm)):
            kert = None                         # RFC 9110: a gyenge ETag itt sosem egyezik
        start = int(kert[6:].split("-")[0]) if kert else 0
        h.send_response(206 if kert else 200)
        if kert:
            h.send_header("Content-Range", f"bytes {start}-{len(tartalom) - 1}/{len(tartalom)}")
        if jel:
            h.send_header("ETag", jel)
        if lm:
            h.send_header("Last-Modified", lm)
        h.send_header("Content-Length", str(len(tartalom) - start))
        h.end_headers()
        if h.head:
            return
        veg = len(tartalom) if darab is None else min(len(tartalom), start + darab)
        for i in range(start, veg, 16384):
            h.wfile.write(tartalom[i:min(i + 16384, veg)])
            if szunet:
                time.sleep(szunet)
        if veg < len(tartalom):
            h.wfile.flush()
            h.close_connection = True
            h.connection.shutdown(socket.SHUT_RDWR)
    return valaszol


def varj(feltetel, mp=20):
    veg = time.monotonic() + mp
    while time.monotonic() < veg:
        if feltetel():
            return True
        time.sleep(0.01)
    return False


client = make_client(8)
_sorszam = iter(range(10_000))


def kezelo(*utak, threads=1, **kw):
    """Friss kezelo sajat mappaval; a naplosorokat a ``naplo`` attributum gyujti."""
    kw.setdefault("client", client)
    mgr = DownloadManager(TMP / f"m{next(_sorszam)}", threads, **kw)
    mgr.add_urls([BASE + ut for ut in utak])
    naplok[id(mgr)] = []
    mgr.on_event = lambda kind, p: naplok[id(mgr)].append(p) if kind == "log" else None
    return mgr


naplok = {}


def futtat(mgr):
    mgr.start()
    if not varj(lambda: not mgr.running, 30):
        mgr.stop()
        return False
    return True


def hely(mgr, ut):
    return mgr.outdir / mgr.items[BASE + ut].path


def tartalma(mgr, ut):
    """A letoltott fajl tartalma; None, ha nincs meg (ne a teszt szalljon el)."""
    try:
        return hely(mgr, ut).read_bytes()
    except OSError:
        return None


def probal(muvelet):
    """A muvelet eredmenye, vagy a kivetel szovege."""
    try:
        return muvelet()
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"


def felig(mgr, ut, legalabb=100_000):
    """Letoltes inditasa, majd leallitasa, amint megvan egy darabja."""
    mgr.start()
    elem = mgr.items[BASE + ut]
    varj(lambda: elem.done >= legalabb, 10)
    mgr.stop()
    varj(lambda: not mgr.running)
    H.keresek.clear()
    return elem


eredeti_sleep = DownloadManager._sleep
varakozasok = []
DownloadManager._sleep = lambda self, mp: varakozasok.append(mp)      # ne varjunk a tesztben

# ================================================================ 1. letoltes
print("--- 1.1 Halozatkimaradas: a kapcsolodas is ujraprobalhato ---")
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    holt = s.getsockname()[1]
mgr = DownloadManager(TMP / "kimaradas", 1, client=client)
mgr.add_urls([f"http://127.0.0.1:{holt}/a.bin"])
kesobb = []


def visszater(self, mp):
    """A masodik varakozas alatt "visszajon a halozat"."""
    varakozasok.append(mp)
    if len(varakozasok) == 2:
        kesobb.append(Kiszolgalo(("127.0.0.1", holt), H))
        threading.Thread(target=kesobb[0].serve_forever, daemon=True).start()


H.utak = {"/a.bin": fajl(b"megjott")}
DownloadManager._sleep = visszater
futtat(mgr)
elem = mgr.snapshot()[0]
check("a halozat visszatertekor a fajl elkeszul", elem.status == Status.DONE,
      f"{elem.status} {elem.error} varakozasok: {varakozasok}")
for s in kesobb:
    s.shutdown()
    s.server_close()
DownloadManager._sleep = lambda self, mp: varakozasok.append(mp)

varakozasok.clear()


class HamisTanusitvany:
    def stream(self, *a, **k):
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")


mgr = kezelo("/a.bin", client=HamisTanusitvany())
futtat(mgr)
elem = mgr.snapshot()[0]
check("hibas tanusitvanynal viszont nincs ertelme varni",
      elem.status == Status.ERROR and not varakozasok and "CERTIFICATE" in elem.error,
      f"{elem.error} {varakozasok}")

print("\n--- 1.2 Szakado, de halado kapcsolat ---")
H.utak = {"/v.bin": folytathato(lambda: ADAT, etag=lambda: '"v"', darab=60_000)}
mgr = kezelo("/v.bin")
futtat(mgr)
check("60 KB-onkent szakado kapcsolaton is elkeszul", tartalma(mgr, "/v.bin") == ADAT,
      mgr.snapshot()[0].error)
H.utak = {"/v.bin": folytathato(lambda: ADAT, etag=lambda: '"v"', darab=0)}
mgr = kezelo("/v.bin")
H.keresek.clear()
check("ha egy bajt sem jon, tovabbra is feladja", futtat(mgr)
      and mgr.snapshot()[0].status == Status.ERROR and len(H.keresek) == letolto.MAX_RETRIES,
      f"{len(H.keresek)} keres")

print("\n--- 1.3 Menet kozben kicserelt fajl ---")
UJ = os.urandom(450_000)
tartalom = [ADAT]
H.utak = {"/w.bin": folytathato(lambda: tartalom[0], szunet=0.01)}
mgr = kezelo("/w.bin")
felig(mgr, "/w.bin")
tartalom[0] = UJ
futtat(mgr)
check("azonosito nelkul az eltero meret leplezi le", tartalma(mgr, "/w.bin") == UJ,
      str(mgr.snapshot()[0].status))

tartalom, jel = [ADAT], ['"egy"']
H.utak = {"/x.bin": folytathato(lambda: tartalom[0], etag=lambda: jel[0], if_range=False,
                                szunet=0.01)}
mgr = kezelo("/x.bin")
felig(mgr, "/x.bin")
tartalom[0], jel[0] = ADAT[::-1], '"ketto"'      # azonos meret, mas tartalom
futtat(mgr)
check("az If-Range-et mellozo kiszolgalonal a valasz ETagje",
      tartalma(mgr, "/x.bin") == ADAT[::-1], str(mgr.snapshot()[0].status))

H.utak = {"/y.bin": folytathato(lambda: ADAT[::-1], lm=DATUM)}
mgr = kezelo("/y.bin")
part = hely(mgr, "/y.bin").with_name("y.bin.part")
part.parent.mkdir(parents=True)
part.write_bytes(ADAT[:5000])
os.utime(part, (1_600_000_000, 1_600_000_000))   # 2020: regebbi, mint a szerveri fajl
futtat(mgr)
check("allapot nelkuli, regi .part: a szerveri datum dont",
      tartalma(mgr, "/y.bin") == ADAT[::-1])
mgr = kezelo("/y.bin")
part = hely(mgr, "/y.bin").with_name("y.bin.part")
part.parent.mkdir(parents=True)
part.write_bytes(ADAT[::-1][:5000])              # friss darab: folytathato
H.keresek.clear()
futtat(mgr)
check("a friss .part viszont folytatodik", [k[2] for k in H.keresek] == ["bytes=5000-"]
      and tartalma(mgr, "/y.bin") == ADAT[::-1], str(H.keresek))

print("\n--- 1.4 Gyenge ETag ---")
H.utak = {"/n.bin": folytathato(lambda: ADAT, etag=lambda: 'W/"n"', lm=DATUM, szunet=0.01)}
mgr = kezelo("/n.bin")
felig(mgr, "/n.bin")
futtat(mgr)
check("a folytatast a Last-Modified vedi", H.keresek and H.keresek[0][3] == DATUM,
      str(H.keresek))
check("es nem kezdi elolrol", len(H.keresek) == 1 and tartalma(mgr, "/n.bin") == ADAT
      and not any("nem folytatja" in s for s in naplok[id(mgr)]), str(naplok[id(mgr)]))
H.utak = {"/n.bin": folytathato(lambda: ADAT, etag=lambda: 'W/"n"', szunet=0.01)}
mgr = kezelo("/n.bin")
felig(mgr, "/n.bin")
futtat(mgr)
check("ha mas azonosito nincs, If-Range sem megy ki", H.keresek[0][2:] != (None, None)
      and H.keresek[0][3] is None and tartalma(mgr, "/n.bin") == ADAT, str(H.keresek))

print("\n--- 1.5 Megszakitott feluliras folytatasa ---")
H.utak = {"/f.bin": folytathato(lambda: ADAT, etag=lambda: '"f"', szunet=0.01)}
mgr = kezelo("/f.bin")
hely(mgr, "/f.bin").parent.mkdir(parents=True)
hely(mgr, "/f.bin").write_bytes(b"regi" * 100)
mgr.mark_for_redownload(mgr.snapshot()[0])
felig(mgr, "/f.bin")
check("kozben a regi fajl a helyen marad", tartalma(mgr, "/f.bin") == b"regi" * 100)
futtat(mgr)
kert = [k[2] for k in H.keresek if k[0] == "GET"]
check("a mar letoltott resz nem vesz karba", kert and kert[0] not in (None, "bytes=0-"),
      str(kert))
check("a vegen az uj fajl van a helyen", tartalma(mgr, "/f.bin") == ADAT)

print("\n--- 1.6 Tomoritett fajl, tomoritett atvitel ---")
puffer = io.BytesIO()
with tarfile.open(fileobj=puffer, mode="w:gz") as t:
    info = tarfile.TarInfo("alma.txt")
    info.size = 5
    t.addfile(info, io.BytesIO(b"alma\n"))
CSOMAG = puffer.getvalue()
H.utak = {"/cs.tar.gz": fajl(CSOMAG, Content_Encoding="gzip")}
mgr = kezelo("/cs.tar.gz")
futtat(mgr)
check("a .tar.gz bitre azonos marad", tartalma(mgr, "/cs.tar.gz") == CSOMAG,
      (tartalma(mgr, "/cs.tar.gz") or b"")[:4].hex())
check("es a merete is ellenorizheto",
      mgr._remote_size(BASE + "/cs.tar.gz") == len(CSOMAG))

print("\n--- 1.7 Tartalom nelkuli es hianyos valaszok ---")
H.utak = {"/202": lap("majd kesobb", kod=202), "/204": lambda h: h.kuld(204),
          "/300": lap("valassz", kod=300)}
mgr = kezelo("/202", "/204", "/300")
futtat(mgr)
check("202, 204, 300: hiba, nem fajl",
      [i.status for i in mgr.snapshot()] == [Status.ERROR] * 3
      and not any(hely(mgr, ut).exists() for ut in H.utak),
      str([(str(i.status), i.error) for i in mgr.snapshot()]))


def tartomany_nelkul(h):
    """206-ot kuld, de nem mondja meg, honnan valo a darab."""
    if h.headers.get("Range") and not h.head:
        return h.kuld(206, ADAT[:1000], ETag='"t"')
    h.kuld(200, ADAT, ETag='"t"')


H.utak = {"/t.bin": tartomany_nelkul}
mgr = kezelo("/t.bin")
part = hely(mgr, "/t.bin").with_name("t.bin.part")
part.parent.mkdir(parents=True)
part.write_bytes(ADAT[:3000])
mgr.snapshot()[0].validator = '"t"'
futtat(mgr)
check("Content-Range nelkuli 206: elolrol", tartalma(mgr, "/t.bin") == ADAT,
      str(mgr.snapshot()[0].error))


def darabolt(h):
    """Ismeretlen hosszu (chunked) valasz; a HEAD mas hosszt mond."""
    if h.head:
        return h.kuld(200, b"x" * 9999)
    h.send_response(200)
    h.send_header("Transfer-Encoding", "chunked")
    h.end_headers()
    h.wfile.write(b"5\r\nalmak\r\n0\r\n\r\n")


H.utak = {"/d.php": darabolt}
mgr = kezelo("/d.php")
mgr.fetch_sizes(mgr.snapshot())
futtat(mgr)
elem = mgr.snapshot()[0]
check("ismeretlen hossznal a letoltott meret a vegleges",
      (elem.status, elem.done, elem.total) == (Status.DONE, 5, 5),
      f"{elem.status} {elem.done}/{elem.total}")

# ================================================================ 2. kezelo
print("\n--- 2.1 Utkozo nevek ---")
H.utak = {"/docs": fajl(b"lap"), "/docs/a.pdf": fajl(b"a"), "/docs/b.pdf": fajl(b"b"),
          "/z.bin": fajl(b"z" * 10), "/z.bin.part": fajl(b"part"),
          "/k/a": fajl(b"elso"), "/k": fajl(b"mappa neve")}
mgr = kezelo(*H.utak, threads=4)
futtat(mgr)
check("fajl es mappa azonos neven: mind elkeszul",
      all(i.status == Status.DONE for i in mgr.snapshot()),
      str([(i.path, str(i.status), i.error[:40]) for i in mgr.snapshot()]))
check("mindegyik a sajat tartalmaval", tartalma(mgr, "/docs") == b"lap"
      and tartalma(mgr, "/docs/a.pdf") == b"a"
      and tartalma(mgr, "/z.bin") == b"z" * 10
      and tartalma(mgr, "/z.bin.part") == b"part"
      and tartalma(mgr, "/k") == b"mappa neve")
check("az egy mappaba valok egyutt maradnak",
      hely(mgr, "/docs/a.pdf").parent == hely(mgr, "/docs/b.pdf").parent)
masik = DownloadManager(mgr.outdir, 1, client=client)
masik.load_state()
masik.add_urls([BASE + "/docs/c.pdf"])
check("ujrainditas utan is ugyanoda kerul az uj fajl",
      hely(masik, "/docs/c.pdf").parent == hely(mgr, "/docs/a.pdf").parent)

nev = safe_component(quote("漢" * 95) + ".pdf")
check("a hosszu, nem latin betus nev is elfer (Linux: 255 bajt)",
      len(nev.encode()) + len(".part") <= 255 and nev.endswith(".pdf"), str(len(nev.encode())))
check("a rovid ekezetes nev valtozatlan", safe_component("őszi.pdf") == "őszi.pdf")

print("\n--- 2.2 Egyetlen HTTP-kliens ---")
darab = []
eredeti_make = letolto.make_client
letolto.make_client = lambda *a, **k: (darab.append(1), time.sleep(0.05), eredeti_make(*a, **k))[2]
H.utak = {f"/s{n}.bin": fajl(b"s") for n in range(8)}
mgr = kezelo(*H.utak, threads=8, client=None)
futtat(mgr)
mgr.close()
letolto.make_client = eredeti_make
check("nyolc szal is egy klienst hasznal", len(darab) == 1, str(len(darab)))

print("\n--- 2.3 A lemezrol eltunt fajl ---")
H.utak = {"/k/a.bin": fajl(b"a" * 100)}
mgr = kezelo("/k/a.bin")
futtat(mgr)
elem = mgr.snapshot()[0]
shutil.rmtree(hely(mgr, "/k/a.bin").parent)
mgr.classify_existing(mgr.snapshot())
check("az ellenorzes eszreveszi", (elem.status, elem.done) == (Status.PENDING, 0),
      f"{elem.status} {elem.done}")
check("az osszesito is koveti", (mgr.totals.done_files, mgr.totals.bytes_done) == (0, 0),
      str(mgr.totals))
futtat(mgr)
check("es a torolt mappaval egyutt ujra letolti", elem.status == Status.DONE
      and hely(mgr, "/k/a.bin").is_file(), elem.error)

print("\n--- 2.4 Meglevo fajl elfogadasa ---")
H.utak = {"/q.bin": lambda h: h.kuld(405) if h.head else h.kuld(200, b"q" * 3000),
          "/h.bin": lambda h: h.kuld(200, b"h" * 500, Content_Length="0" if h.head else "500")}
mgr = kezelo("/q.bin", "/h.bin")
for ut, meret in (("/q.bin", 1000), ("/h.bin", 500)):
    hely(mgr, ut).parent.mkdir(parents=True, exist_ok=True)
    hely(mgr, ut).write_bytes(b"q" * meret)
q, h_elem = mgr.snapshot()
q.total = 3000                                   # korabbrol tudjuk a meretet
check("HEAD nelkul az ismert meret dont: a csonka fajl nem ep", not mgr.is_intact(q))
check("a HEAD-re kuldott 0 hossz nem 'serult'", mgr.is_intact(h_elem))
futtat(mgr)
check("a csonka fajl ujratoltodik", hely(mgr, "/q.bin").stat().st_size == 3000)

for mod, ep in ((Existing.SKIP, 1), (Existing.REDOWNLOAD, 0)):
    mgr = kezelo("/q.bin", existing=mod)
    hely(mgr, "/q.bin").parent.mkdir(parents=True)
    hely(mgr, "/q.bin").write_bytes(b"q" * 1000)
    H.keresek.clear()
    itelet = []
    mgr.classify_existing(mgr.snapshot(), lambda i, ok, lista=itelet: lista.append(ok))
    check(f"{mod.name}: a beallitas dont, keres nelkul", itelet == [bool(ep)] and not H.keresek,
          f"{itelet} {H.keresek}")
    if mod == Existing.SKIP:
        mgr.mark_intact(mgr.snapshot()[0])
        check("a kihagyott fajl merete nem szamit igazoltnak", mgr.snapshot()[0].total == 0,
              str(mgr.snapshot()[0].total))

allj = threading.Event()
allj.set()
itelet = []
mgr.classify_existing(mgr.snapshot(), lambda i, ok: itelet.append(ok), stop=allj)
check("megszakitott ellenorzes: a nem vizsgalt fajlrol nincs itelet", not itelet, str(itelet))

print("\n--- 2.5 Futas kozbeni valtozasok ---")


def lassu(h):
    h.send_response(200)
    h.send_header("Content-Length", "3")
    h.end_headers()
    if not h.head:
        time.sleep(0.4)
        h.wfile.write(b"abc")


H.utak = {f"/r{n}.bin": lassu for n in range(3)}
mgr = kezelo(*H.utak)
H.keresek.clear()
mgr.start()
varj(lambda: H.keresek)
mgr.set_selected([BASE + "/r1.bin"], False)
try:
    mgr.load_state()
    elutasitva = False
except RuntimeError:
    elutasitva = True
check("futo letoltes alatt a lista nem cserelheto le", elutasitva)
varj(lambda: not mgr.running)
check("a varakozas kozben kivett pipa ervenyes",
      [k[1] for k in H.keresek] == ["/r0.bin", "/r2.bin"], str(H.keresek))

H.utak = {f"/e{n}.bin": fajl(b"e") for n in range(3)}
mgr = kezelo(*H.utak, threads=2)


def torott(kind, payload):
    """Mintha a kimenetet lezartak volna alolunk ("letolto ... | head -1")."""
    if kind == "log" and threading.current_thread().name == "dl":
        raise BrokenPipeError("lezart kimenet")


mgr.on_event = torott
check("hibazo kiiras mellett sem akad el orokre", futtat(mgr) and mgr._active == 0,
      f"elo szalak: {mgr._active}")

futott = []
mgr = kezelo("/e0.bin")
mgr.on_event = lambda kind, p: futott.append(mgr.running) if kind == "finished" else None
futtat(mgr)
check("a 'finished' esemenykor mar ujra indithato", futott == [False], str(futott))

print("\n--- 2.6 Serult allapotfajl ---")
OUT = TMP / "serult"
OUT.mkdir(parents=True)
(OUT / STATE_FILE).write_text(
    '{"version":2,"items":{'
    '"http://a/inf":{"path":"a/inf","total":Infinity},'
    '"http://a/ures":{"path":"a/n\\u0000l","total":5},'
    '"http://a/fel":{"path":"a/fel\\ud800","total":5},'
    '"http://a/jo":{"path":"a/jo","total":5}}}', encoding="utf-8")
mgr = DownloadManager(OUT, 1, client=client)
ok = probal(mgr.load_state)
check("vegtelen meret, nulla vagy kodolhatatlan jel az utban: a tobbi megmarad",
      ok is None and set(mgr.items) == {"http://a/ures", "http://a/fel", "http://a/jo"},
      f"{ok} {sorted(mgr.items)}")
check("es a hibas ut helyett ujat kapnak",
      mgr.items.get("http://a/ures", Item("", "")).path == "a/ures"
      and mgr.items.get("http://a/fel", Item("", "")).path == "a/fel")
mgr.add_urls(["http://a/uj"])
mgr.items["http://a/uj"].label = "\ud800"         # kodolhatatlan jel egy mentett mezoben
ok = probal(lambda: mgr.store.save(mgr.items, force=True))
vissza = probal(lambda: json.loads(mgr.store.path.read_text(encoding="utf-8"))["items"])
check("a mentest sem akasztja meg", ok is None and set(vissza) == set(mgr.items), str(ok))
(OUT / STATE_FILE).write_text("[" * 200_000, encoding="utf-8")
ok = probal(DownloadManager(OUT, 1, client=client).store.load)
check("a vegtelen melyen egymasba agyazott JSON sem", ok == {}, str(ok)[:80])

print("\n--- 2.7 Jelszo a cimben ---")
check("a mappa neveben nincs benne",
      url_to_relpath("http://nev:titok@h/a.pdf").as_posix() == "h/a.pdf",
      url_to_relpath("http://nev:titok@h/a.pdf").as_posix())
sorok = []
eredeti_info = letolto.file_log.info
letolto.file_log.info = lambda *a: sorok.append(a[0] % a[1:] if len(a) > 1 else a[0])
letolto.note("Letoltes: http://nev:titok@h/a.pdf -> x; http://h:80/b?x=@")
letolto.file_log.info = eredeti_info
check("a naplofajlban sincs", "titok" not in sorok[0] and "http://h:80/b?x=@" in sorok[0],
      str(sorok))

# ================================================================ 3. atvizsgalas
print("\n--- 3.1 Hibas cimek es jelolesek ---")


def vizsgal(gyoker="/", **kw):
    sorok.clear()
    kw.setdefault("depth", 0)
    sc = Scanner(ScanConfig(BASE + gyoker, **kw), client, sorok.append, threading.Event())
    try:
        res = sc.run()
    except Exception as exc:
        return [f"{type(exc).__name__}: {exc}"], []
    return [u.replace(BASE, "") for u in res.files], [u.replace(BASE, "") for u in res.pages]


H.utak = {"/": lap('<a href="a.pdf">a</a><a href="http://pelda.hu:port/x.pdf">hibas port</a>'
                   '<a href="b\x01.pdf">vezerlojel</a><a href="z.pdf">z</a>')}
fajlok, lapok = vizsgal(same_host=False)
check("a hibas cimu hivatkozas nem viszi el a tobbit", fajlok == ["/a.pdf", "/z.pdf"],
      str(fajlok))
check("es a naploban nyoma marad", any("hibás a címük" in s and "2" in s for s in sorok),
      str(sorok))
mgr = kezelo("/")
mgr.add_urls(["http://pelda.hu:port/x.pdf"])
check("a meretek lekerdezeset sem", probal(lambda: mgr.fetch_sizes(mgr.snapshot())) == 1)

eredeti_decl = letolto.HTMLParser.parse_html_declaration


def regi_python(self, i):
    """A 2025 kozepe elotti kiadasok (python.org: 3.11.9, 3.12.10) viselkedese."""
    if self.rawdata.startswith("<![", i):
        raise AssertionError("expected name token at '<![ endif]'")
    return eredeti_decl(self, i)


letolto.HTMLParser.parse_html_declaration = regi_python
p = LinkExtractor()
try:
    p.feed('<a href="1">a</a><![ endif]--><a href="2">b</a>')
    p.close()
except AssertionError:
    p.links.append("AssertionError")
letolto.HTMLParser.parse_html_declaration = eredeti_decl
check("a hibas <![...] utan is folytatja (regi Pythonon is)", p.links == ["1", "2"],
      str(p.links))

H.utak = {"/": lap('<a href="1.html">1</a><a href="2.html">2</a><a href="a.pdf">a</a>'),
          "/1.html": lap("bumm"), "/2.html": lap('<a href="b.pdf">b</a>')}
eredeti_feed = LinkExtractor.feed


def robbano(self, data):
    if "bumm" in data:
        raise RuntimeError("varatlan hiba")
    eredeti_feed(self, data)


LinkExtractor.feed = robbano
fajlok, lapok = vizsgal(depth=1)
LinkExtractor.feed = eredeti_feed
check("egy varatlan hibaju lap nem dobja el a talalatokat", fajlok == ["/a.pdf", "/b.pdf"],
      str(fajlok))

print("\n--- 3.2 Kodolasok ---")
nev = quote("/árlista_őszi.pdf")
latin2 = '<html><head><meta charset="iso-8859-2"></head><a href="árlista_őszi.pdf">x</a>'
regi_meta = ('<meta http-equiv="Content-Type" content="text/html; charset=windows-1250">'
             '<a href="árlista_őszi.pdf">x</a>')
for cim, torzs, ctype in (
        ("iso-8859-2, csak a <meta> jeloli", latin2.encode("iso-8859-2"), "text/html"),
        ("windows-1250, regi alaku <meta>", regi_meta.encode("cp1250"), "text/html"),
        ("a fejlec erosebb a <meta>-nal", latin2.encode(), "text/html; charset=utf-8"),
        ("UTF-16 BOM", latin2.encode("utf-16"), "text/html"),
        ("ismeretlen kodolasnev: UTF-8", latin2.encode(), "text/html; charset=nincs-ilyen")):
    H.utak = {"/": lap(torzs, ctype)}
    fajlok, _ = vizsgal()
    check(cim, [quote(f, safe="/%") for f in fajlok] == [nev], str(fajlok))

print("\n--- 3.3 robots.txt ---")
rules = RobotsRules.parse("\ufeffUser-agent: *\nDisallow: /tiltott/")
check("a BOM-mal mentett fajl elso csoportja is ervenyes",
      not rules.allowed("http://h/tiltott/a.pdf"))
H.utak = {"/": lap('<a href="tiltott/a.pdf">a</a><a href="tiltott/b.pdf">b</a>'
                   '<a href="c.pdf">c</a>'),
          "/robots.txt": lap("User-agent: *\nDisallow: /tiltott/", "text/plain")}
fajlok, _ = vizsgal()
check("a tiltas miatt kimarado fajlokrol szol",
      fajlok == ["/c.pdf"] and any("Kimaradt 2" in s and "robots.txt" in s for s in sorok),
      str(sorok))

print("\n--- 3.4 Hivatkozasok ---")
H.utak = {"/": lap(r'<a href="files\a.pdf?x=\1">x</a>')}
check("a visszaperjel az utban perjel", vizsgal()[0] == [r"/files/a.pdf?x=\1"],
      str(vizsgal()[0]))
H.utak = {"/": lap('<frame src="menu.pdf"><object data="o.swf"></object><track src="f.vtt">')}
check("frame, object, track", vizsgal()[0] == ["/menu.pdf", "/o.swf", "/f.vtt"],
      str(vizsgal()[0]))
H.utak = {"/": lap(f'<a href="{BASE}">kezdolap</a><a href="lista">l</a><a href="a.pdf">a</a>'),
          "/lista": lap('<a href="/">vissza</a><a href="lista">onmaga</a><a href="uj">u</a>')}
fajlok, lapok = vizsgal("", depth=1)
check("a kezdolap perjellel es anelkul egy lap", lapok == ["/", "/lista"], str(lapok))
check("a mar bejart lap nem kerul a fajlok koze is", fajlok == ["/a.pdf", "/uj"], str(fajlok))
port = srv.server_address[1]
check("a kiirt alapertelmezett port, a nagybetu es a felhasznalonev nem masik oldal",
      letolto.host_key("http://nev:x@Pelda.HU:80/") == letolto.host_key("http://pelda.hu/")
      and letolto.host_key("http://pelda.hu:8080/") != letolto.host_key("http://pelda.hu/")
      and letolto.host_key("http://pelda.hu:443/") != letolto.host_key("https://pelda.hu/"))

print("\n--- 3.5 Atmeneti hiba a kezdolapon ---")
letolto.PAGE_RETRY_WAIT = 0.01
alkalom = []


def elso_ket_hiba(h):
    alkalom.append(1)
    if len(alkalom) == 1:
        return h.kuld(503)
    if len(alkalom) == 2:
        h.close_connection = True                # bontott kapcsolat valasz nelkul
        return h.connection.shutdown(socket.SHUT_RDWR)
    lap('<a href="a.pdf">a</a>')(h)


H.utak = {"/": elso_ket_hiba}
fajlok, _ = vizsgal()
check("egy 503 es egy bontott kapcsolat utan is megvan", fajlok == ["/a.pdf"], str(sorok))
H.utak = {"/": lambda h: h.kuld(503)}
H.keresek.clear()
vizsgal()
check("de nem probalkozik orokke",
      len([k for k in H.keresek if k[1] == "/"]) == letolto.PAGE_TRIES)

# ================================================================ 4. parancssor
print("\n--- 4. Parancssor ---")


def cli(*args):
    """A parancssori mod folyamaton belul: (kilepesi kod, kimenet)."""
    ki = io.StringIO()
    with contextlib.redirect_stdout(ki), contextlib.redirect_stderr(ki):
        letolto.logging.getLogger().handlers.clear()
        try:
            kod = letolto.main([*args])
        except SystemExit as exc:
            kod = exc.code
    letolto.close_file_log()
    return kod, ki.getvalue()


OUT = TMP / "cli"
H.utak = {"/": lap('<a href="a.pdf">a</a><a href="b.zip">b</a>'), "/a.pdf": fajl(b"elso"),
          "/b.zip": fajl(b"zip")}
kod, ki = cli(BASE + "/nincs", "-o", str(OUT))
check("elerhetetlen kezdolap: 1-es kilepesi kod", kod == 1, f"{kod}")
kod, ki = cli(BASE + "/", "-o", str(OUT), "-e", "*.pdf")
celfajl = next(OUT.rglob("a.pdf"), None)
check("a '*.pdf' alak is ervenyes szuro", kod == 0 and celfajl is not None
      and not list(OUT.rglob("b.zip")), ki)
check("atiranyitott kimenetben nincs haladassor", "\r" not in ki, repr(ki[-200:]))
H.utak["/a.pdf"] = fajl(b"masodik")
kod, ki = cli(BASE + "/", "-o", str(OUT), "-e", "pdf")
check("alapbol a mar letoltott fajl marad", probal(lambda: celfajl.read_bytes()) == b"elso"
      and "már megvan: 1" in ki, ki)
kod, ki = cli(BASE + "/", "-o", str(OUT), "-e", "pdf", "--meglevo", str(Existing.REDOWNLOAD))
check("--meglevo újratöltés tenyleg ujratolt", probal(lambda: celfajl.read_bytes()) == b"masodik", ki)

OUT2 = TMP / "cli2"
mgr = DownloadManager(OUT2, 1, client=client)
mgr.add_urls([BASE + "/a.pdf"], selected=False)  # a feluleten kivettek a pipajat
mgr.close()
kod, ki = cli(BASE + "/", "-o", str(OUT2), "-e", "pdf")
check("amit a parancssorban kernek, az pipa nelkul is letoltodik",
      next(OUT2.rglob("a.pdf"), None) is not None, ki)
check("gepnev nelkuli cim: hibas kapcsolo", cli("https://", "-o", str(OUT))[0] == 2)
check("a nagybetus sema viszont jo",
      cli(BASE.replace("http", "HTTP") + "/", "-o", str(OUT), "-e", "pdf")[0] == 0)
check("a pontosvesszos felsorolas is", parse_ext_filter("*.pdf; .ZIP") == {"pdf", "zip"})
check("a html cimke tovabbra is kulon kapcsolo", HTML_LABEL == "html")
check("az elem uj mezoi nem kerulnek a fajlba",
      not {"force", "fresh"} & set(Item(url="u", path="p").as_dict()))

DownloadManager._sleep = eredeti_sleep
print("\n=== OSSZEGZES: %d / %d ===" % (sum(R), len(R)))
client.close()
srv.shutdown()
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(0 if all(R) else 1)
