"""A 2.1-es felulet-javitasok regresszios tesztjei (valodi ablakkal).

1. hibas szam a Szalak/Melyseg mezoben: a gombok uzenetet adnak, a bezaras nem akad meg;
2. az atvizsgalas "foglalt" allapota az ellenorzes vegeig tart;
3. atvizsgalas kozben a celkonyvtar nem cserelheto ki a kezelo alol;
4. a lecserelt kezelo kesve erkezo esemenyei nem keverednek az uj listaba;
5. a felulirasi kerdes "Egyik sem" valasza egyszerre mindre nemet mond.
"""
import shutil
import sys
import tempfile
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(_HERE), str(_HERE.parent)]
import testsrv
import letolto

srv = testsrv.serve(8816)
BASE = "http://127.0.0.1:8816/"
TMP = Path(tempfile.gettempdir()) / "letolto_gui_javitasok"
shutil.rmtree(TMP, ignore_errors=True)
R = []


def check(name, ok, info=""):
    R.append(bool(ok))
    print(("[OK]   " if ok else "[HIBA] ") + name + (f"  -> {info}" if info else ""))


import tkinter as tk

cap = {}
orig = tk.Tk.mainloop
tk.Tk.mainloop = lambda self: cap.setdefault("app", self)
SETTINGS = testsrv.temp_settings(letolto, "gui_javitasok")
letolto.run_gui()
app = cap["app"]
tk.Tk.mainloop = orig
letolto_gui = sys.modules["letolto_gui"]

uzenetek = []
letolto_gui.messagebox.showerror = lambda *a, **k: uzenetek.append(a)
letolto_gui.messagebox.showinfo = lambda *a, **k: uzenetek.append(a)


def pump(seconds, amig=None):
    veg = time.time() + seconds
    while time.time() < veg:
        app.update()
        time.sleep(0.02)
        if amig is not None and amig():
            return True
    return amig is None


app.v_url.set(BASE)
app.v_dir.set(str(TMP / "cel"))
app.v_depth.set(0)

print("--- 1. Hibas szam a mezokben ---")
app.v_threads.set("abc")                  # a Spinboxba barmi begepelheto
uzenetek.clear()
app._scan()
check("az Atvizsgalas uzenetet ad, nem nyel el kivetelt", len(uzenetek) == 1, str(uzenetek))
check("es nem indul el", not app.scanning)
try:
    app._save_settings()
    ok = True
except tk.TclError:
    ok = False
check("a beallitasok mentese nem szall el", ok)
check("a hibas mezo helyett a gyari ertek ment", '"threads": 4' in SETTINGS.read_text("utf-8"),
      SETTINGS.read_text("utf-8")[:200])
app.v_threads.set(4)
app.v_depth.set("x")
uzenetek.clear()
app._scan()
check("a hibas melyseg is uzenet", len(uzenetek) == 1 and not app.scanning, str(uzenetek))
app.v_depth.set(0)

print("\n--- 2-3. A foglalt allapot az ellenorzes vegeig tart ---")
testsrv.H.stall = 0.01
app._scan()
check("atvizsgalas fut", app.scanning)
mgr = app.manager
eredeti_meretek = mgr.fetch_sizes


def lassu_meretek(*a, **k):
    time.sleep(1.0)                       # legyen ido latni az ellenorzes alatti allapotot
    return eredeti_meretek(*a, **k)


mgr.fetch_sizes = lassu_meretek

latott = []


def figyel():
    # a bejaras utan, de az ellenorzes vegeig a gomb szurke marad
    if app.manager is not None and app.manager.items and app.scanning:
        latott.append(str(app.b_scan["state"]))
    return not app.scanning


app.v_dir.set(str(TMP / "masik"))
uzenetek.clear()
app._scan()                               # Enter az URL-mezoben, mikozben fut
app._start()
check("kozben a kezelo nem cserelodik", app.manager is mgr)
check("es szol, miert nem", len(uzenetek) >= 1, str(uzenetek))
pump(3, amig=lambda: figyel() and False)   # az automatikus betoltes sem cserel
check("az automatikus betoltes sem csereli le", app.manager is mgr)
app.v_dir.set(str(TMP / "cel"))
pump(30, amig=figyel)
testsrv.H.stall = 0
mgr.fetch_sizes = eredeti_meretek
check("az atvizsgalas veget ert", not app.scanning)
check("a talalatok utan, ellenorzes alatt a gomb szurke",
      latott and all(s == "disabled" for s in latott), str(set(latott)))
check("a vegen a gomb ujra el", str(app.b_scan["state"]) == "normal")

print("\n--- 4. A lecserelt kezelo kesoi esemenyei ---")
regi = app.manager
regi_elem = next(iter(regi.items.values()))
app.v_dir.set(str(TMP / "harmadik"))
pump(0.2)
uj = app._ensure_manager()
check("uj kezelo jott letre", uj is not None and uj is not regi)
regi.on_event("item", regi_elem)          # a regi kezelo munkasszalanak kesoi hangja
regi.on_event("finished", None)
app.b_start.configure(state="disabled")   # mintha az uj letoltes futna
pump(0.5)
check("a regi elem nem kerult az uj tablazatba", not app.tree.exists(regi_elem.url))
check("a regi 'finished' nem allitotta vissza a gombokat",
      str(app.b_start["state"]) == "disabled")
app.b_start.configure(state="normal")

print("\n--- 5. 'Egyik sem' a felulirasi kerdesben ---")
app.v_dir.set(str(TMP / "cel"))
pump(0.2)
m = app._ensure_manager()
kesz = [i for i in m.items.values() if i.status == letolto.Status.DONE]
if len(kesz) < 2:                         # ha meg nincs letoltve semmi, toltsunk le
    m.start()
    pump(60, amig=lambda: not m.running)
    kesz = [i for i in m.items.values() if i.status == letolto.Status.DONE]
check("van tobb kesz fajl", len(kesz) >= 2, str(len(kesz)))
m.set_selected([i.url for i in kesz], True)
hivasok = []


class Kamu:
    def __init__(self, parent, path, remaining):
        hivasok.append(remaining)
        self.result = "egyiksem"


app.overwrite_dialog = Kamu
app._confirm_overwrites(m)
check("csak egyszer kerdez", len(hivasok) == 1, str(hivasok))
check("mindrol lekerult a pipa", not any(i.selected for i in kesz))
check("egyik sem lett felulirasra jelolve", not any(i.force for i in kesz))

app._on_close()
print("\n=== OSSZEGZES: %d / %d ===" % (sum(R), len(R)))
srv.shutdown()
sys.exit(0 if all(R) else 1)
