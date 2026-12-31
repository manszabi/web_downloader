"""A 2.2-es felulet-javitasok regresszios tesztjei (valodi ablakkal).

1. a megjegyzett "Meglevo fajl" beallitas az elso kezelohoz is eljut;
2. az eredmenytelen atvizsgalas nem uriti ki a listat, a hibas cim el sem indul;
3. letoltes utan az Inditas nem kerdez ra az epp letoltott fajlokra, a zaroszoveg
   megmondja, mi tortent;
4. a megszakitott ellenorzes nem jeloli serultnek azt, amit meg sem nezett;
5. a lemezrol eltunt fajl ismet letoltendo, es nem kerdez ra a felulirasara;
6. a "Korabbi allapot" futo letoltes alatt nem cserelheti le a listat;
7. az "ujratoltes" beallitas a mar meglevo fajlokra is ervenyes;
8. egy esemenykezelo hibaja nem tunik el nyomtalanul.
"""
import json
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(_HERE), str(_HERE.parent)]
import testsrv
import letolto
from letolto import Existing, Status

R = []


def check(name, ok, info=""):
    R.append(bool(ok))
    print(("[OK]   " if ok else "[HIBA] ") + name + (f"  -> {info}" if info else ""), flush=True)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    fajlok = {"/a.bin": b"a" * 3000, "/b.bin": b"b" * 4000}
    lassu = 0.0
    keresek = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        H.keresek.append((self.command, self.path))
        torzs, kod, tipus = H.fajlok.get(self.path), 200, "application/octet-stream"
        if self.path == "/":
            torzs, tipus = b'<a href="a.bin">a</a><a href="b.bin">b</a><a href="c.bin">c</a>', \
                "text/html"
        if torzs is None:
            torzs, kod = b"", 404
        if self.command == "HEAD":
            time.sleep(H.lassu)
        self.send_response(kod)
        self.send_header("Content-Type", tipus)
        self.send_header("Content-Length", str(len(torzs)))
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            for i in range(0, len(torzs), 1000):
                self.wfile.write(torzs[i:i + 1000])
                if self.path != "/":
                    time.sleep(H.lassu)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    do_HEAD = do_GET


srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_address[1]}/"
TMP = Path(tempfile.gettempdir()) / "letolto_gui_megbizhatosag"
shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

import tkinter as tk

cap = {}
orig = tk.Tk.mainloop
tk.Tk.mainloop = lambda self: cap.setdefault("app", self)
SETTINGS = testsrv.temp_settings(letolto, "gui_megbizhatosag")
SETTINGS.write_text(json.dumps({"url": BASE, "dir": str(TMP / "cel"), "threads": 1,
                                "existing": str(Existing.SKIP)}), encoding="utf-8")
letolto.run_gui()
app = cap["app"]
tk.Tk.mainloop = orig
letolto_gui = sys.modules["letolto_gui"]

uzenetek = []
letolto_gui.messagebox.showerror = lambda *a, **k: uzenetek.append(a)
letolto_gui.messagebox.showinfo = lambda *a, **k: uzenetek.append(a)
kerdesek = []


class Kamu:
    """A felulirasi ablak helyett: feljegyzi a kerdest, es nemet mond."""

    def __init__(self, parent, path, remaining):
        kerdesek.append(path.rsplit("/", 1)[-1])
        self.result = "nem"


app.overwrite_dialog = Kamu


def pump(seconds, amig=None):
    veg = time.time() + seconds
    while time.time() < veg:
        app.update()
        time.sleep(0.01)
        if amig is not None and amig():
            return True
    return amig is None


def naplo():
    return app.log.get("1.0", "end")


def vizsgal():
    app._scan()
    pump(20, amig=lambda: not app.scanning)


def letolt():
    """Az Inditas gomb, majd varakozas a zaroszovegre."""
    kerdesek.clear()
    app._start()
    pump(20, amig=lambda: str(app.b_start["state"]) == "normal")
    pump(0.4)                             # a zaroszoveget utana sem irhatja felul semmi


def elem(nev):
    return next(i for i in app.manager.snapshot() if i.path.endswith(nev))


print("--- 1. A megjegyzett beallitas ---")
app._ensure_manager()
check("a mentett 'kihagyas' a kezelohoz is eljut", app.manager.existing == Existing.SKIP,
      str(app.manager.existing))
app.v_existing.set(str(Existing.VERIFY))

print("\n--- 2. Hibas cim, eredmenytelen atvizsgalas ---")
for cim in ("https://", "http://pelda.hu:port/", "pelda.hu"):
    app.v_url.set(cim)
    uzenetek.clear()
    app._scan()
    check(f"{cim!r}: uzenet, es nem indul el", len(uzenetek) == 1 and not app.scanning,
          str(uzenetek))
    pump(5, amig=lambda: not app.scanning)
app.v_url.set(BASE)
vizsgal()
check("a lista megvan", len(app.manager.items) == 4 and "bin" in app._ext_vars,
      str(sorted(app._ext_vars)))
app.v_url.set(BASE + "nincs/")
vizsgal()
check("egy elerhetetlen oldal nem uriti ki a listat es a panelt",
      len(app.tree.get_children()) == 4 and "bin" in app._ext_vars, str(sorted(app._ext_vars)))
check("az allapotsor megmondja", "nem olvasható be" in app.v_status.get(), app.v_status.get())
app.v_url.set(BASE)

print("\n--- 3. Letoltes utan ---")
eredeti_sleep = letolto.DownloadManager._sleep
letolto.DownloadManager._sleep = lambda self, mp: None
letolt()
check("ket fajl kesz, a harmadik hibas", [str(elem(n).status) for n in
      ("a.bin", "b.bin", "c.bin")] == ["kész", "kész", "hiba"])
check("a zaroszoveg a hibasat is megmondja", "1 fájl hibás" in app.v_status.get(),
      app.v_status.get())
H.fajlok["/c.bin"] = b"c" * 100
letolt()
check("az ujrainditas nem kerdez ra az epp letoltottekre", not kerdesek, str(kerdesek))
check("a hibas viszont elkeszul", elem("c.bin").status == Status.DONE)
check("es a zaroszoveg is ezt mondja", app.v_status.get().startswith("Kész"), app.v_status.get())
app._toggle_files([elem("a.bin").url])    # a felhasznalo maga pipalja ki ujra
letolt()
check("a kezzel ujra kipipaltra viszont rakerdez", kerdesek == ["a.bin"], str(kerdesek))

print("\n--- 4. Megszakitott ellenorzes ---")
app.v_url.set(BASE)
eredeti_ellenorzes = app.manager.classify_existing


def megszakitva(items, on_each=None, stop=None):
    app.scan_stop.set()                   # mintha pont ekkor nyomtak volna meg a gombot
    return eredeti_ellenorzes(items, on_each, stop)


app.manager.classify_existing = megszakitva
vizsgal()
app.manager.classify_existing = eredeti_ellenorzes
check("a nem vizsgalt fajlok 'kesz' allapota megmarad",
      [str(elem(n).status) for n in ("a.bin", "b.bin")] == ["kész", "kész"],
      str([(i.path[-6:], str(i.status)) for i in app.manager.snapshot()]))
vizsgal()

print("\n--- 5. A lemezrol eltunt fajl ---")
cel = app.manager.outdir
(cel / elem("a.bin").path).unlink()
vizsgal()
check("uj atvizsgalas utan ismet varakozik, kipipalva",
      (elem("a.bin").status, elem("a.bin").selected) == (Status.PENDING, True),
      f"{elem('a.bin').status} {elem('a.bin').selected}")
check("a tablazatban is", app.tree.item(elem("a.bin").url)["values"][5] == "várakozik",
      str(app.tree.item(elem("a.bin").url)["values"]))
check("a tobbirol lekerult a pipa", not elem("b.bin").selected)
letolt()
check("ujra letoltodik, kerdes nelkul", (cel / elem("a.bin").path).is_file() and not kerdesek)
(cel / elem("a.bin").path).unlink()       # most atvizsgalas nelkul, rogton Inditas
letolt()
check("Inditaskor is eszreveszi", (cel / elem("a.bin").path).is_file() and not kerdesek,
      str(kerdesek))

print("\n--- 6. Korabbi allapot futo letoltes alatt ---")
H.lassu = 0.15
app.manager.mark_for_redownload(elem("a.bin"))
app.manager.mark_for_redownload(elem("b.bin"))
app._start()
pump(5, amig=lambda: elem("a.bin").status == Status.RUNNING)
regi_elem = elem("a.bin")
uzenetek.clear()
app._load_state()
check("uzenetet ad, a lista marad", len(uzenetek) == 1 and elem("a.bin") is regi_elem,
      str(uzenetek))
pump(20, amig=lambda: str(app.b_start["state"]) == "normal")
H.lassu = 0.0
check("a letoltes rendben befejezodik", elem("b.bin").status == Status.DONE
      and app.manager.totals.done_files == app.manager.totals.files, str(app.manager.totals))

print("\n--- 7. 'Ujratoltes' beallitas ---")
app.v_existing.set(str(Existing.REDOWNLOAD))
H.fajlok["/a.bin"] = b"A" * 3000          # azonos meret, uj tartalom
vizsgal()
check("a meglevo fajlok kipipalva maradnak", all(elem(n).selected for n in
      ("a.bin", "b.bin", "c.bin")), str([(i.path[-6:], i.selected) for i in
                                         app.manager.snapshot()]))
letolt()
check("es kerdes nelkul ujratoltodnek", not kerdesek
      and (cel / elem("a.bin").path).read_bytes() == b"A" * 3000, str(kerdesek))
app.v_existing.set(str(Existing.VERIFY))
letolto.DownloadManager._sleep = eredeti_sleep

print("\n--- 8. Naplo ---")
bejegyzesek = []
eredeti_error = letolto.log.error
letolto.log.error = lambda *a, **k: bejegyzesek.append((a, k))
app.after(0, lambda: 1 // 0)
pump(0.3)
letolto.log.error = eredeti_error
check("egy esemenykezelo hibaja a naplofajlba kerul", len(bejegyzesek) == 1
      and "exc_info" in bejegyzesek[0][1], str(bejegyzesek)[:120])
check("es a feluleten is latszik", "ZeroDivisionError" in naplo(), naplo()[-120:])
for n in range(letolto.LOG_MAX_LINES):
    app._write_log(f"{n}. uzenet\nmasodik sora")
sorok = int(app.log.index("end-1c").split(".")[0])
check("tobbsoros uzenetekkel is a korlat alatt marad", sorok <= letolto.LOG_MAX_LINES + 1,
      f"{sorok} sor")

app._on_close()
print("\n=== OSSZEGZES: %d / %d ===" % (sum(R), len(R)))
srv.shutdown()
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(0 if all(R) else 1)
