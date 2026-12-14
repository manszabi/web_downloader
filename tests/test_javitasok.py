"""A 2.1-es hibajavitasok regresszios tesztjei (ablak nelkul).

Mindegyik pont egy korabban hibasan mukodo esetet ir le:

1. a perjelre vegzodo cim fajlneve ne utkozzon a benne levo fajlok mappajaval;
2. a 206-os valasz Content-Range kezdete is szamit (rossz tartomany -> ujrakezdes);
3. a kezdolap atiranyitasa masik gepnevre nem dobja el a hivatkozasokat;
4. az elerhetetlen (404) lap nem kerul fajlkent a listaba, az SVG nem "html";
5. az allapotfajl utvonala nem mutathat a celkonyvtaron kivulre;
6. a hibas allapotfajl-bejegyzes nem viszi el a betoltest;
7. a parancssor a hibas szamokat es cimeket mar az elejen visszautasitja.
"""
import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(_HERE), str(_HERE.parent)]
import letolto
from letolto import (STATE_FILE, DownloadManager, ScanConfig, Scanner, Status,
                     is_safe_relpath, make_client, parse_content_range_start,
                     url_to_relpath)

R = []


def check(name, ok, info=""):
    R.append(bool(ok))
    print(("[OK]   " if ok else "[HIBA] ") + name + (f"  -> {info}" if info else ""))


TMP = Path(tempfile.gettempdir()) / "letolto_teszt_javitasok"


def fresh(name):
    d = TMP / name
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    return d


DATA = os.urandom(100_000)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    rossz_tartomany = True        # a "/rossz.bin" az elso Range-kerest elrontja

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/octet-stream", extra=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_HEAD = None                # lent allitjuk be

    def do_GET(self):
        host = self.headers.get("Host", "")
        path = self.path
        if path == "/robots.txt":
            return self._send(404)
        if path == "/start" and host.startswith("127.0.0.1"):
            # a kezdolap atiranyit a "localhost" nevre
            port = host.rsplit(":", 1)[1]
            return self._send(301, extra=[("Location", f"http://localhost:{port}/lap/")])
        if path == "/lap/":
            html = (b'<a href="a.pdf">a</a> <a href=" b.zip ">b</a> '
                    b'<a href="hianyzo.html">404</a> <a href="kep.svg">svg</a> '
                    b'<a href="alap.html">lap</a>')
            return self._send(200, html, "text/html; charset=utf-8")
        if path == "/lap/alap.html":
            return self._send(200, b"<p>ures</p>", "text/html")
        if path == "/lap/kep.svg":
            return self._send(200, b"<svg xmlns='http://www.w3.org/2000/svg'/>",
                              "image/svg+xml")
        if path in ("/lap/a.pdf", "/lap/b.zip"):
            return self._send(200, b"x" * 10)
        if path == "/rossz.bin":
            rng = self.headers.get("Range")
            if rng and H.rossz_tartomany:
                # hibas gyorsitotar: 206, de nem a kert helyrol
                H.rossz_tartomany = False
                chunk = DATA[10:]
                return self._send(206, chunk, extra=[
                    ("Content-Range", f"bytes 10-{len(DATA) - 1}/{len(DATA)}"),
                    ("ETag", '"e1"'), ("Accept-Ranges", "bytes")])
            return self._send(200, DATA, extra=[("ETag", '"e1"'), ("Accept-Ranges", "bytes")])
        return self._send(404)


H.do_HEAD = H.do_GET

srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
client = make_client(4)

# ---------------------------------------------------------------- 1.
print("--- 1. Perjelre vegzodo cim ---")
lap = url_to_relpath("http://h/docs/")
fajl = url_to_relpath("http://h/docs/a.pdf")
check("a /docs/ fajlneve index.html", lap.as_posix() == "h/docs/index.html", lap.as_posix())
check("a /docs/a.pdf mappaja nem utkozik vele", fajl.parent.as_posix() == "h/docs")
check("a gyoker valtozatlan", url_to_relpath("http://h/").as_posix() == "h/index.html")
check("a perjel nelkuli cim valtozatlan", url_to_relpath("http://h/docs").as_posix() == "h/docs")
check("query a perjeles cimen", url_to_relpath("http://h/d/?p=1").name.startswith("index_"))

# ---------------------------------------------------------------- 2.
print("\n--- 2. Content-Range kezdete ---")
check("kezdet kiolvasasa", parse_content_range_start("bytes 100-199/1234") == 100)
check("csillagos alak", parse_content_range_start("bytes */1234") is None)
check("ures", parse_content_range_start(None) is None)

OUT = fresh("tartomany")
url = f"http://127.0.0.1:{PORT}/rossz.bin"
mgr = DownloadManager(OUT, 1, client=client)
mgr.load_state()
mgr.add_urls([url])
item = mgr.items[url]
dest = OUT / item.path
dest.parent.mkdir(parents=True, exist_ok=True)
dest.with_name(dest.name + ".part").write_bytes(DATA[:5000])   # felkesz darab
item.validator = '"e1"'
mgr._download(item)
check("a rossz tartomany utan is ep fajl lett", dest.is_file() and dest.read_bytes() == DATA,
      f"{item.status} {item.error}")
check("es kesz", item.status == Status.DONE, item.status)

# ---------------------------------------------------------------- 3-4.
print("\n--- 3-4. Atiranyitott kezdolap, 404-es lap, SVG ---")
naplo = []
cfg = ScanConfig(root=f"http://127.0.0.1:{PORT}/start", depth=1)
res = Scanner(cfg, client, naplo.append, threading.Event()).run()
nevek = sorted(u.rsplit("/", 1)[-1] for u in res.files)
check("az atiranyitas utan is megvannak a fajlok", {"a.pdf", "b.zip"} <= set(nevek), str(nevek))
check("a szokozzel korulvett href is ertelmezve", "b.zip" in nevek, str(nevek))
check("a 404-es lap nem fajl", "hianyzo.html" not in nevek, str(nevek))
check("az SVG fajl, nem lap", "kep.svg" in nevek and
      not any(p.endswith("kep.svg") for p in res.pages), str(res.pages))
check("a rendes allap bejarva", any(p.endswith("alap.html") for p in res.pages), str(res.pages))
check("a 404 a naploban", any("HTTP 404" in s for s in naplo), str(naplo[-3:]))

# ---------------------------------------------------------------- 5.
print("\n--- 5. Utvonal az allapotfajlbol ---")
for rossz in ("../kint.bin", "/etc/passwd", "a/../../kint.bin", "C:/Windows/x.dll",
              "C:x.dll", "", STATE_FILE):
    check(f"elutasitva: {rossz!r}", not is_safe_relpath(rossz))
check("rendes ut elfogadva", is_safe_relpath("pelda.hu/docs/a.pdf"))

OUT = fresh("allapot")
kint = TMP / "kint.bin"
kint.unlink(missing_ok=True)
(OUT / STATE_FILE).write_text(json.dumps({"version": 2, "items": {
    "http://h/a.bin": {"url": "http://h/a.bin", "path": "../kint.bin"},
    "http://h/b.bin": {"url": "http://h/b.bin", "path": "h/b.bin"},
}}), encoding="utf-8")
mgr = DownloadManager(OUT, 1, client=client)
mgr.load_state()
uj = mgr.items["http://h/a.bin"].path
check("a kifele mutato ut ujrakepezve", is_safe_relpath(uj) and uj.startswith("h/"), uj)
check("a rendes ut megmaradt", mgr.items["http://h/b.bin"].path == "h/b.bin")

# ---------------------------------------------------------------- 6.
print("\n--- 6. Hibas allapotfajl-bejegyzesek ---")
OUT = fresh("hibas")
(OUT / STATE_FILE).write_text(json.dumps({"version": 2, "items": {
    "x": 5, "y": None, "z": [1, 2],
    "http://h/c.bin": {"url": "http://h/c.bin", "path": "h/c.bin", "label": 7,
                       "validator": 12, "error": None},
    "http://h/d.bin": {"url": 99, "path": "h/d.bin"},
}}), encoding="utf-8")
mgr = DownloadManager(OUT, 1, client=client)
try:
    mgr.load_state()
    ok = True
except Exception as exc:          # noqa: BLE001
    ok = False
    print("   ", type(exc).__name__, exc)
check("a betoltes nem szall el", ok)
check("csak az ertelmes bejegyzes maradt", list(mgr.items) == ["http://h/c.bin"], str(list(mgr.items)))
c = mgr.items.get("http://h/c.bin")
check("a mezok tipusa rendbe teve", c is not None and c.label == "7" and c.validator is None
      and c.error == "", repr(c))

# ---------------------------------------------------------------- 7.
print("\n--- 7. Parancssori ellenorzes ---")
for args in (["-t", "0"], ["-t", "99"], ["-d", "-1"], ["-t", "x"], ["ftp://h/"]):
    try:
        letolto.main([*args, "--no-gui", "-o", str(TMP / "cli")])
        kod = 0
    except SystemExit as exc:
        kod = exc.code
    check(f"elutasitva: {' '.join(args)}", kod == 2, str(kod))

print("\n=== OSSZEGZES: %d / %d teszt sikeres ===" % (sum(R), len(R)))
client.close()
srv.shutdown()
sys.exit(0 if all(R) else 1)
