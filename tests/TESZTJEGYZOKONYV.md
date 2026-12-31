# Felülvizsgálat, hibajavítás és mérési jegyzőkönyv

Környezet: Python 3.12.3, httpx 0.28.1, Ubuntu 24.04. Minden mérés saját teszt-HTTP-szerverrel
(`testsrv.py`) készült, amely Range, ETag, gzip, „Range-t nem támogató" és lassítható végpontokat
kínál, hogy a hálózati hibák szimulálhatók legyenek.

---

## 1. Az eredeti verzióban talált hibák

| # | Hiba | Következmény | Bizonyíték |
|---|------|--------------|-----------|
| 1 | A scanner teljes válaszokat olvasott a memóriába (`r.text`), a Content-Type ellenőrzése előtt | Egy 5 MB-os, kiterjesztés nélküli hivatkozás 10,2 MB memóriacsúcsot okozott; nagy fájloknál gigabájtokat is jelenthet | `tracemalloc` mérés: csúcs 10,2 MB |
| 2 | `bs4 + html.parser` a hivatkozások kigyűjtésére | A leglassabb és legpazarlóbb elérhető kombináció | lásd 2. pont |
| 3 | Nem kérte az `Accept-Encoding: identity`-t | Tömörítve küldő szervernél a lemezen lévő bájtszám (kicsomagolt) és a Range-eltolás (tömörített) eltér → **néma fájlsérülés** folytatáskor | elvi; a tesztszerveren azért nem jött elő, mert az eldobta a Range-t |
| 4 | Hiányzott az `If-Range` validátor | Ha a fájl közben megváltozik a szerveren, két különböző verzió darabjai állnak össze | MDN Range-requests ajánlás |
| 5 | Windows-on foglalt fájlnevek (`CON.txt`, `NUL`) | A fájl Windowson **nem hozható létre** – a Microsoft dokumentációja szerint kiterjesztéssel együtt is foglalt | teszt: `['127.0.0.1_8765/files/CON.txt']` |
| 6 | Szünet közben a státusz „letöltés" maradt | Félrevezető felület | teszt C) |
| 7 | Nem volt újrapróbálkozás | Egyetlen átmeneti hálózati hiba véglegesen elbukta a fájlt | – |
| 8 | `_update_total` 150 ms-enként végigjárta az egész listát | 20 000 elemnél másodpercenként ~130 000 fölösleges művelet | kódelemzés |
| 9 | Szálanként külön `requests.Session` | Nincs kapcsolat-újrahasznosítás a szálak között | kódelemzés |
| 10 | Korlátlanul növő naplóablak | Hosszú futásnál memóriaszivárgás a GUI-ban | kódelemzés |
| 11 | Leállításkor minden hátralévő munka elindult, csak hogy azonnal kivételt dobjon | Lassú leállás, fölösleges eseményáradat | kódelemzés |
| 17 | Újraindítás után a program a **saját, hibátlanul letöltött fájljaira** is rákérdezett volna a felülírásnál, mert a kész elemekről nem került le a pipa | Az Indítás után modális kérdések sorozata olyan fájlokra, amelyeket senki nem akart újratölteni; a GUI-teszt emiatt végtelenül várt | a repó `tests/` szerkezetében futtatva derült ki |
| 16 | Az átvizsgálás nem vette figyelembe, mi van már meg a lemezen: a felhasználónak kellett kézzel kipipálgatnia a már meglévőket | Ismételt futtatásnál könnyű volt fölöslegesen újratölteni, vagy épp kihagyni egy sérült fájlt | tervezési hiányosság |
| 15 | Az átvizsgálás a kézi kiterjesztés-szűrő alapján **eldobta** a nem kért találatokat | A felhasználó nem is látta, mi van még az oldalon; szűrőváltáshoz újra kellett vizsgálni | tervezési hiányosság |
| 19 | A DPI-javítás felénél a beillesztés nem illeszkedett, de a másik fele igen: `self.scale` definiálatlanul maradt volna | A GUI azonnal összeomlott volna induláskor | a saját ellenőrző futás fogta meg, mielőtt kiadtam volna |
| 18 | `os.replace` újrapróbálkozás nélkül | Windowson a víruskereső / keresőindexelő pillanatnyi zárolása `PermissionError`-ral eldobta a kész fájlt | dokumentált Windows-jelenség, teszttel szimulálva |
| 17 | Az útvonalhossz-korlát csak a *relatív* útra vonatkozott | Hosszú célkönyvtárnál (pl. `C:\Users\...\Documents\...`) a teljes út átléphette a Windows 260 karakteres MAX_PATH korlátját | mérés: 12 szintű URL + hosszú célmappa |
| 16 | A névütközést kis-nagybetű-érzékenyen vizsgálta | Windowson a `Jelentes.PDF` és a `jelentes.pdf` **ugyanaz a fájl** – az egyik felülírta volna a másikat | teszt: két URL, egy fájl |
| 15 | A parancssori kimenetben `·` és `…` szerepelt | Magyar Windows-konzolon (cp852) fájlba irányítva `UnicodeEncodeError` | kódlap-ellenőrzés minden üzenetre |
| 14 | A célkönyvtárban már meglévő fájlt pusztán a *létezése* alapján fogadta el késznek | Egy máshonnan odakerült **csonka fájl** véglegesen késznek látszott, és soha nem töltődött le rendesen | teszt: 100 000 bájtos csonka fájl „kész" státuszt kapott a 300 000 helyett |
| 13 | A szálszám a `ThreadPoolExecutor` létrehozásakor rögzült; a léptető átállítása futás közben nem csinált semmit | A felhasználó azt hihette, gyorsított, közben nem történt semmi | mérés: 2→8 állítás után is 2 munkásszál |
| 12 | Összeomlás után a GUI üresen indult: az állapot megvolt a lemezen, de csak külön gombnyomásra jelent meg | A felhasználó azt hihette, elveszett a munkája, és elölről kezdte | teszt: indulás után 0 sor a táblázatban |

## 2. HTML-elemzők mérése (1,17 MB HTML, 10 000 hivatkozás)

Valós RSS-csúcs, alfolyamatonként mérve:

| Megoldás | Idő | Többletmemória |
|---|---|---|
| **stdlib `HTMLParser` (a választott)** | **182 ms** | **+0,0 MB** |
| `bs4` + `html.parser` (az eredeti) | 1364 ms | +29,4 MB |
| `bs4` + `lxml` | 500 ms | +30,0 MB |
| `bs4` + `lxml` + `SoupStrainer` | ~1278 ms* | +9,3 MB* |
| `lxml.html.iterlinks` | 119 ms | +13,6 MB |
| `selectolax` (lexbor) | 51 ms | +14,8 MB |

\*tracemalloc-kal mérve. A `selectolax` a leggyorsabb, de C-fordítású külső csomagot igényel;
a szabványkönyvtári elemző 7,5-szer gyorsabb az eredetinél, **nem épít DOM-ot**, és nulla
függőséget igényel. Ezért lett ez az alapértelmezett.

## 3. Írási puffer mérése (200 MB kiírása)

| Puffer | Sebesség |
|---|---|
| `buffering=0` | 137 MB/s |
| **256 KB (a választott)** | **547 MB/s** |
| 1 MB (az első verzióban) | 428 MB/s |
| 8 MB | 453 MB/s |

A 256 KB egyszerre gyorsabb *és* biztonságosabb: `kill -9` esetén kevesebb adat vész el.
Mellé 5 másodpercenként explicit `flush()` került.

## 4. Hálózati adagolás

A `iter_bytes(256 KB)` a mérés szerint 256 KB-ot visszatart, mielőtt átadná: lassú vonalon
minden megszakításkor ennyi haladás veszne el. Paraméter nélküli `iter_bytes()` esetén az adat
azonnal, ~16 KB-os adagokban érkezik – a rendszerhívások számát az írási puffer fogja össze.
Ez a 12-szeres megszakításos teszten mérhető: a részfájl körönként nő
(114 KB → 229 KB → … → 1,36 MB), az első verzió beállításával viszont végig 0 bájt maradt.

## 5. Végleges tesztek

```
GUI-szinkron, beállítások (test_gui_szinkron)  54 / 54
Windows-specifikus ellenőrzések (test_windows)  49 / 49
Válogatás, kiterjesztések (test_valogatas.py)  48 / 48
Funkcionális teszt (test_letolto.py)            30 / 30
Épség és felülírás (test_epseg.py, Xvfb)       28 / 28
GUI-válogatás (test_gui_valogatas.py, Xvfb)    19 / 19
Élő szálszám-változtatás (test_szalak.py)      18 / 18
Meglévő fájlok (test_meglevo.py)               16 / 16
GUI végponttól végpontig (test_gui.py, Xvfb)   15 / 15
Terhelés és összeomlás (test_terheles.py)      14 / 14
Összeomlás utáni folytatás (test_osszeomlas)   11 / 11
-------------------------------------------------------
Összesen                                      302 / 302
ruff check          (ruff.toml szerint)   All checks passed
mypy letolto.py                           Success: no issues found
```

A lint beállításai a `ruff.toml`-ban vannak rögzítve (`target-version = "py311"`,
`line-length = 100`, a fenti szabálykészlet), így a `ruff check` kapcsolók nélkül is
ugyanazt jelenti minden gépen. Ez azért lényeges, mert a `sys.version_info < (3, 11)`
őrre tett `# noqa: UP036` csak py311-es célverzió mellett indokolt: alacsonyabb
célverziónál a ruff „fölösleges noqa"-ként (RUF100) jelezte volna.

Kiemelt esetek:

* **12 egymást követő megszakítás** ugyanazon az 5 MB-os fájlon → a végeredmény bitre azonos
  (MD5-egyezés), a részfájl minden körben nőtt.
* **`kill -9` letöltés közben** → 1 065 KB megmaradt a lemezen, az új példány pontosan onnan
  folytatta, a végeredmény ép.
* **`kill -9` után a GUI újraindítása** → gombnyomás nélkül megjelenik mind a 3 fájl, az
  állapotsor jelzi a folytathatót, az Indítás pedig a részfájltól viszi tovább; a végeredmény
  mindhárom fájlnál bitre azonos.
* **Sérült állapotfájl** (`{ ez nem json ]]`) → nem omlik össze, üres állapottal indul.
* **20 000 elem**: +14,1 MB memória (~1 KB/elem), felvétel 0,58 s, mentés 0,11 s, visszatöltés 0,42 s.
* **16 szál** párhuzamosan: +3,0 MB memória, minden fájl kész.
* **Szálszám-kapcsolgatás**: 6 gyors váltás (1→6→1→12→3→16→2) 48 fájl letöltése közben –
  minden fájl elkészült, nem maradt elárvult szál (`_active == 0`) és nem maradt `.part`.
* **GUI 2000 sorral**: felvétel 83 ms, kirajzolás 0,48 s, ezután 20 frissítési kör 1 ms.
* **Átvitel**: 60 MB egy szálon 0,75 s alatt (80 MB/s, helyi hálózaton).

## 5.b Windows 11 specifikus ellenőrzések

Minden ellenőrzés a `test_windows.py`-ban fut, Linuxon is, a Windows-szabályok szimulálásával.

| Terület | Mit csinál a program |
|---|---|
| Foglalt eszköznevek | `CON`, `PRN`, `AUX`, `NUL`, `CONIN$`, `CONOUT$`, `COM0-9`, `LPT0-9` (a `¹²³` jelekkel együtt) – kiterjesztéssel és a pont előtti szóközzel együtt is (`CON.txt` és `CON .txt` -> `_CON.txt`, `_CON .txt`). A CPython `ntpath.isreserved()` ellenőrzésével egyeztetve, ami Linuxon is futtatható. |
| Tiltott karakterek | `< > : " / \ | ? *` és a vezérlőkarakterek cseréje; záró pont és szóköz levágása (a Windows némán levágná, és eltérő nevet kapnál) |
| MAX_PATH (260) | A **teljes** út (célkönyvtár + relatív út) 240 karakter alatt marad; szükség esetén rövidít és rövid jelet fűz a névhez, a kiterjesztést megtartva. Ugyanígy viselkedik Linuxon is, hogy a mappa átvihető legyen. |
| Kis-/nagybetű | A névütközést kis-nagybetűre érzéketlenül vizsgálja, mert az NTFS sem tesz köztük különbséget |
| Alternatív adatfolyam (ADS) | A kettőspont cseréje megakadályozza, hogy `fajl.txt:stream` alakú név jöjjön létre |
| Fájlzárolás | `atomic_replace()` rövid, növekvő várakozással ötször újrapróbálja a cserét, ha víruskereső vagy indexelő fogja a fájlt |
| Nagy DPI | `SetProcessDpiAwareness(1)` a `Tk()` előtt, majd `tk scaling` és az ablak/oszlopszélességek arányos igazítása – Windows 11-en a 125-150%-os nagyítás az alapértelmezett új gépeken |
| Konzol kódlap | A parancssori kimenet minden karaktere ábrázolható cp852 és cp1250 kódlapon; ezen felül a kimenet UTF-8-ra van állítva `errors="replace"`-szel |
| Beállítások helye | Windowson `%APPDATA%\PyLetolto\beallitasok.json`, máshol a home könyvtár |
| Indító `.bat` | Tiszta ASCII, CRLF sorvégek, Python 3.11+ ellenőrzés, `.venv`, és jelzi, ha a rendszeren nincs bekapcsolva a hosszú útvonalak támogatása |

Végponttól végpontig futó ellenőrzés valós letöltéssel, Windows-ellenes nevekből:

```
127.0.0.1_8802/w/_CON.txt          <- CON.txt
127.0.0.1_8802/w/_nul.pdf          <- nul.pdf
127.0.0.1_8802/w/pont/a.txt        <- "pont./a.txt"
127.0.0.1_8802/w/szokoz/b.txt      <- "szokoz /b.txt"
127.0.0.1_8802/w/Nagy.PDF          <- Nagy.PDF
127.0.0.1_8802/w/nagy_66b0e987.pdf <- nagy.pdf (ütközne Windowson)
127.0.0.1_8802/w/hosszu...hos_a2324068.dat  <- 150 karakteres név
PROBLEMAK: nincs
```

## 5/b. A kiterjesztés-szinkron és a beállítás-gomb felülvizsgálata

A két új funkció (kétirányú kiterjesztés-szinkron, „Beállítások mappája" gomb) átnézésekor
talált és javított hibák:

| # | Hiba | Következmény | Bizonyíték |
|---|------|--------------|-----------|
| 20 | Az Intéző hívása listás `Popen(["explorer", "/select,..."])` alakban | A `list2cmdline` a *teljes* paramétert idézőjelbe teszi, ha az útvonalban szóköz van (`explorer "/select,C:\Users\Kis Béla\..."`). Az Intéző ezt nem érti: **nem a fájlt jelöli ki, hanem a Dokumentumok mappát nyitja meg.** Márpedig a `%APPDATA%` úton a magyar felhasználónevek jó része szóközös | `subprocess.list2cmdline` kimenete; a jelenség a Microsoft/WSL #7603 és a click #2994 hibajegyben is dokumentált. Javítás: egyetlen parancssztring, az idézőjel a `/select,` **után** |
| 21 | Az `explorer` név szerint indult | A `CreateProcess` `lpApplicationName=NULL` mellett a **futó folyamat munkakönyvtárát** is végignézi a rendszerkönyvtár előtt - egy letöltött, odakerült `explorer.exe` indulhatna el helyette. Egy letöltőprogramnál ez nem elméleti | a CreateProcess keresési sorrendje. Javítás: `%WINDIR%\explorer.exe` teljes úttal, idézőjelben |
| 22 | A mező vesszővel tagol, a kiterjesztés-címke viszont tartalmazhat vesszőt (`adat.2024,csv` → `2024,csv`) | A panelről a mezőbe írva a címke két hamis kiterjesztésre esett volna szét, és a következő igazításkor **magától lekerült volna a pipa** a fájlokról | `ext_label("http://a/b/adat.2024,csv") == "2024,csv"`. Javítás: az ilyen címkét a mező nem írja le és nem is veszi el (`text_representable`) |
| 23 | „Korábbi állapot" betöltése után a kiterjesztés-panel üres maradt | A betöltött fájlokra a csoportos pipálás és - az új szinkron miatt - a kézi mező sem hatott: a felhasználó azt látta, hogy a beírt szűrő nem csinál semmit | teszt: 3 elemű állapotfájl betöltése után 0 elem a panelen. Javítás: a panel a betöltött elemekből is felépül |
| 24 | Régi állapotfájlban nincs `label` mező | A címke nélküli elemekre semelyik kiterjesztés-pipa nem hatott (üres címkéhez nincs jelölőnégyzet) | teszt: `Item(url=".../regi.pdf")` címke nélkül. Javítás: `item_label()` a címből pótolja |
| 25 | Egy pipa átállítása kiterjesztésenként végigjárta a teljes listát, és **minden** sorát újrarajzolta | 20 000 elemnél a hat címke állítgatása hatszoros végigjárás és 120 000 fölösleges sorfrissítés a táblázatban | mérés: 20 000 elem, két címke levétele **21 ms** egyetlen végigjárással, és csak a ténylegesen változó 6 668 sor rajzolódik újra; változatlan állapotnál **egy sor sem** (2 ms). Csúcsmemória 0,7 MB |
| 26 | Az épség-ellenőrzés végén a **teljes** lista újrarajzolódott | Ugyanez a fölösleges munka minden átvizsgálás után; ráadásul a kipipált címkék halmaza sérült fájlonként újraszámolódott | kódelemzés. Javítás: csak az ellenőrzött elemek sorai frissülnek, a címkehalmaz egyszer készül el |

Ugyanebben a körben javított apróbb hiányosságok:

| # | Hiba | Következmény | Bizonyíték |
|---|------|--------------|-----------|
| 27 | A beállításfájl mentése egy lépésben, közvetlenül a végleges helyre írt | Áramszünet vagy összeomlás írás közben csonka JSON-t hagyott volna: a következő indítás elveszítette volna az URL-t, a célkönyvtárat és a szűrőt. Az állapotfájl ezt már helyesen csinálta | kódelemzés. Javítás: `.tmp` fájl + `atomic_replace` (a Windows-os zárolásra újrapróbálkozó csere) |
| 28 | A fájlkezelő indítása `Popen` volt, `wait()` nélkül | POSIX-on minden „Mappa megnyitása" után zombi folyamat maradt a program végéig, és a fájlkezelő a konzolunkra írt. Windowson lényegtelen, máshol nem | teszt: két indítás után a befejezett folyamat begyűjtve. Javítás: `spawn_detached()` - saját munkamenet, elnyelt kimenet, a befejezettek begyűjtése |
| 29 | A GUI-tesztek a **valódi** beállításfájlt írták (`~/.letolto_beallitasok.json`) | Az egyik teszt mentett állapota átszivárgott a következőbe (a mérés közben pl. a HTML-kapcsoló bekapcsolva jött egy korábbi futásból), és a fejlesztő saját beállításai is felülíródtak | `testsrv.temp_settings()` minden GUI-teszthez saját, üres fájlt ad; ellenőrizve, hogy a teljes csomag lefutása után sem jön létre a valódi fájl |
| 30 | A `__pycache__` bekerült a verziókövetésbe, és nem volt `.gitignore` | Fordított bájtkód a repóban | `.gitignore` + a fájlok kivétele a követésből |

Az „egyik sem" állapot jelölése (`(egyik sem)`) azért kellett, mert az üres mező a program
eredeti szabálya szerint „minden kiterjesztést" jelent - enélkül az „Egyik sem" gomb után egy
újabb átvizsgálás mindent visszapipált volna.

## 6. Mit tud most, amit korábban nem

* `If-Range` + ETag/Last-Modified: megváltozott fájl esetén tiszta újratöltés, nem sérült keverék.
* `Accept-Encoding: identity`, és ha a szerver mégis tömörít, a fájl automatikusan
  „nem folytatható" jelölést kap → a következő próbálkozás elölről kezdi ahelyett, hogy sérülne.
* 416-os válasz kezelése: ha a részfájl valójában teljes, egyszerűen véglegesíti.
* Újrapróbálkozás exponenciális várakozással (4 kísérlet), `Retry-After` figyelembevételével.
* Windows-biztos fájlnevek: foglalt eszköznevek, tiltott karakterek, záró pont/szóköz,
  komponens- és teljes úthossz korlátozása, névütközések feloldása.
* Sebesség- és hátralévőidő-kijelzés, „Mappa megnyitása" gomb, korlátozott naplóablak.
* Parancssori mód (`--no-gui`), így szerveren, ütemezve is használható.
* **Épség szerinti automatikus pipálás**: az átvizsgálás után a program háttérben, a beállított
  szálszámmal párhuzamosan megnézi, mi van már meg a célkönyvtárban. Ami ép, arról lekerül a
  pipa (és „kész" státuszt kap); ami hiányzik vagy sérült, az bepipálva marad. Hálózati kérés
  csak a ténylegesen létező fájloknál indul, és ott is csak akkor, ha a méret még nincs igazolva.
* **Felülírás megerősítése**: ha egy már meglévő, ép fájlt kézzel kipipálsz, az Indításkor
  modális ablak kérdez rá - **Igen / Nem / Összes**. Az „Összes" a többi kijelölt fájlra is
  igent mond, és nem kérdez újra; a „Nem" leveszi a pipát, a meglévő fájl marad. Az ablak
  bezárása és az Escape is „nem"-nek számít. A felülírás nem törli előre a régi fájlt: az új
  példány `.part` fájlba készül, és csak a végén cserélődik.
* **Válogatás átvizsgálás után**: a bejárás mostantól *minden* találatot összegyűjt, szűrés
  nélkül, és a felület mutatja a talált kiterjesztéseket darabszámmal (`pdf (12)`, `bin (5)`,
  `(nincs kiterjesztés) (1)`, `html (3)`). Kipipálható, mi kell; az „Összes" / „Egyik sem"
  gombok az egészre hatnak. A fájllistában soronként is van pipa (kattintás a ✓ oszlopra vagy
  szóköz a kijelölt sorokon), fölötte „Összes kijelölése" / „Kijelölés törlése" gombokkal.
  A kijelölés az állapotfájlba kerül, tehát újraindítás után megmarad.
* **HTML-lapok külön kapcsolón**: a kézi kiterjesztés-mező üresen hagyva minden kiterjesztést
  jelent, a HTML-lapokat viszont csak akkor tölti le, ha a „HTML letöltése" be van pipálva -
  így nem árasztják el a listát a bejárt oldalak, de egy kattintással kérhetők.
* **A kiterjesztés-panel és a kézi mező összehangolása**: a „Talált kiterjesztések" pipái és
  az alattuk lévő „Kiterjesztések" mező mindkét irányban követik egymást. Panelen pipálva a
  mezőbe magától beíródik a kipipált címkék listája (`pdf, png`), a html pedig a „HTML
  letöltése" kapcsolóra kerül; a mezőbe gépelve (350 ms szünet után, hogy ne fusson minden
  leütésre) a panel pipái és velük a fájllista kijelölése igazodik. A körkörös felülírást
  közös őrjelző akadályozza meg. Az üres mező továbbra is „minden kiterjesztést" jelent,
  ezért az „egyik sem" állapotnak saját jelölése van: `(egyik sem)`.
* **Beállítások mappája gomb**: külön fájlkezelő-ablakot nyit a beállításfájl helyén, és
  Windowson az Intéző `/select` kapcsolójával rögtön ki is jelöli a fájlt. Ha a fájl még nem
  létezik, a gomb kiírja az aktuális beállításokat, hogy legyen mit megnézni.
* **Meglévő fájlok házirendje** (`Meglévő fájl:` legördülő, illetve `--meglevo` kapcsoló):
  * *kihagyás* – ami ott van, az kész (a régi viselkedés),
  * *méret-ellenőrzés* (alapértelmezett) – HEAD kéréssel összeveti a szerveri mérettel, és csak
    eltérés esetén tölt újra; ha mi töltöttük le és a hossz ismert, hálózati kérés sem kell,
  * *újratöltés* – mindig letölti.
  A régi fájl mindvégig a helyén marad, az új példány `.part` fájlba készül, és csak a végén
  cserélődik – így megszakadó újratöltés esetén sem marad üres kézzel a felhasználó.
  Mérés: 20 meglévő fájl ellenőrzése 0,17 s (letöltés nélkül).
* **Menet közben állítható szálszám**: a fix `ThreadPoolExecutor` helyére saját, dinamikusan
  méretezhető munkásszál-készlet került. A léptető átállítása 0,15 másodpercen belül hat:
  méréssel 2 -> 8 szál 0,4 s alatt, GUI-ból vezérelve 2 -> 10 párhuzamos fájl. Csökkentéskor a
  fölös szálak a folyamatban lévő fájlt még befejezik, így letöltött bájt nem vész kárba.
  A HTTP-kapcsolatkészlet a felső határhoz (32) van méretezve, hogy a növelés ne akadjon el.
* **Automatikus folytatás-felismerés**: induláskor (és a célkönyvtár megváltoztatásakor)
  magától beolvassa a korábbi állapotot, ha talál `_letoltes_allapot.json` fájlt, és kiírja,
  hány fájl folytatható. A beállításokat a `~/.letolto_beallitasok.json` őrzi, így újraindítás
  után a célkönyvtár és az URL is a helyén van.

## 7. Használati sorrend a felületen

1. **URL** és **célkönyvtár** megadása (az utóbbit a program megjegyzi).
2. **Átvizsgálás** - minden találatot összegyűjt, majd ellenőrzi a meglévőket.
3. A **talált kiterjesztések** panelen (vagy a vele szinkronban lévő **Kiterjesztések**
   mezőben) és a **fájllistában** a pipák igazítása.
4. **Indítás** - a már meglévő, mégis kipipált fájloknál rákérdez a felülírásra.

## 8. Ismert korlátok

* A `Content-Disposition` fejlécben megadott fájlnevet nem használja (az URL-ből képzi a nevet).
* A `srcset` attribútumban és a CSS-ben hivatkozott képeket nem gyűjti be.
* Egy célkönyvtárral egyszerre csak egy példány dolgozhat: kettő egymás állapotfájlját és
  `.part` darabjait írná felül.
* A meglévő fájlok ellenőrzése **méret alapján** történik, nem tartalom (ellenőrzőösszeg) alapján:
  az azonos méretű, de eltérő tartalmú fájlt elfogadja. Tartalomellenőrzéshez a szervernek
  ellenőrzőösszeget kellene közölnie, amit a legtöbb nem tesz meg.
* Csak HTTP/1.1 (a HTTP/2 többszálú, streamelt letöltésnél a httpx-nél ismert kockázat).
* JavaScripttel betöltött tartalmat nem lát – ehhez böngészőmotor kellene.
* A robots.txt `Crawl-delay` direktíváját nem veszi figyelembe, csak a tiltásokat.
* A DPI-kezelés `PROCESS_SYSTEM_DPI_AWARE`: a program indulásakor érvényes nagyítással
  számol. Eltérő nagyítású monitorok között áthúzva a felület a Windows képnagyításától
  lesz enyhén elmosódott, amíg újra nem indul. A per-monitor v2 mód élesebb lenne, de a Tk
  nem tud futás közben átméretezni, így ott a felület maradna a régi méretben – ezért
  maradt a rendszerszintű mód.

## 9. A robots.txt, a napló és a felülvizsgálat (2026-08)

Az RFC 9309 szerinti robots.txt-kezelés és a naplófájl bevezetése közben talált hibák:

| # | Hiba | Következmény | Bizonyíték |
|---|------|--------------|-----------|
| 20 | A `RobotFileParser` az **első** illeszkedő sort alkalmazta, prefix-egyezéssel | Az `Allow` sosem tudta felülírni a nála tágabb `Disallow`-ot (`Disallow: /admin/` + `Allow: /admin/nyilvanos` mellett a kivétel is tiltva maradt), a `*` és a záró `$` joker pedig egyáltalán nem működött | `RobotsRules` teszt: a stdlib TILTVA-t adott arra, amit az RFC §2.2.2 enged |
| 21 | Az elérhetetlen `robots.txt` (5xx) ugyanúgy „nincs tiltás"-t jelentett, mint a 404 | Az RFC §2.3.1.4 szerint a kettő nem ugyanaz: az 5xx azt jelenti, hogy *nem tudjuk*, mi a szabály | RFC 9309 §2.3.1.4; új kapcsoló + 3 újrapróbálkozás |
| 22 | A `robots.txt` teljes törzse a memóriába került (`resp.text`) | Ugyanaz a hibaosztály, amit az 1. pontban a HTML-lapoknál már kijavítottunk: egy végtelen válasz elvitte volna a memóriát | teszt: 512 KiB fölötti fájl, a levágott fél sor nem válik szabállyá |
| 23 | A `log.warning(...)` üzenetek sehol nem hagytak nyomot GUI módban | „A mappa megnyitása nem sikerült", „Állapot mentése sikertelen" – pont a hibák vesztek el | a rotáló kezelő most a `letolto` naplózóra is felkerül |
| 24 | `"CON .txt"` (szóköz a pont előtt) nem lett átnevezve | Windowson ez is a CON eszközt jelenti, a fájl **nem hozható létre** – a letöltés hibára futott volna | `ntpath.isreserved("CON .txt")` = True, a miénk hamisat adott |
| 25 | A `CONIN$`, `CONOUT$`, `COM0`, `LPT0` nevek hiányoztak a listánkról | ugyanaz | a CPython `ntpath._reserved_names` és a Microsoft „Naming a File" dokumentációja |
| 26 | `MAX_ABS_PATH` és `_MAX_PATH`: két név ugyanarra az értékre, de más jelentéssel (teljes út / relatív út) | Félreolvasható kód; a „visszafelé kompatibilis név" megjegyzés ellenére semmi nem használta kívülről | átnevezve `MAX_REL_PATH`-ra |

A felület oldalán: a *robots.txt betartása* kikapcsolása most kiszürkíti az *5xx hibánál leáll*
jelölőnégyzetet, mert kikapcsolt `robots.txt` mellett a program le sem kéri a fájlt. A GUI-teszt
(`test_gui_robots.py`) a jelölőnégyzet helyét, láthatóságát és a szomszédjától mért távolságát is
ellenőrzi, nem csak a viselkedését.

Az egész csomagra 410 teszt fut (ebből 60 a robots.txt, 29 a napló, 19 az új GUI-kapcsoló),
mind sikeres; a `test_robots.py` végponttól végpontig, valódi HTTP-kiszolgálóval is ellenőrzi
az `Allow` felülírást és az 5xx-viselkedést.


## 10. Az elso CI-futasok (2026-08)

A GitHub Actions bevezetese utan a tesztek eloszor futottak **valodi Windowson**.
Harom korbe telt, mig zold lett; minden hiba a tesztek oldalan volt, a program
egyik sem. Ez pontosan az, amit a Windows-ag bevezetesetol vartunk.

| Futas | Linux | Windows | Mi derult ki |
|---|---|---|---|
| 1. | zold | 11/14 | A futtato a gyermek kimenetet cp1252-vel dekodolta (`UnicodeDecodeError` az elso `ő` betunel), es a generalt segedszkriptekbe nyersen bekerult a `C:\Users\...` ut, amit a Python `\U` escape-nek olvas |
| 2. | zold | 12/14 | A "Beallitasok mappaja" gomb Windowson az Intezot inditja, nem az `open_in_file_manager`-t; a DPI-teszt pedig a valodi platformon futtatta a "nem Windows" agat, es nem allitotta vissza a hamis `ctypes.windll`-t |
| 3. | zold | **14/14** | – |

Mellekes, de fontos tanulsag: a `check()` fuggveny eddig nyers kifejezest tarolt
(`R.append(ok)`), igy egy "lista es feltetel" alaku ellenorzes listat tett a
talalati listaba, es a szkript a **vegosszegnel** szallt el `TypeError`-ral. A valodi
hiba helyett tehat egy kovetkezmenyre panaszkodott. Mostantol mindenhol `bool(ok)`
kerul bele.

A futas ideje: Linuxon ~2,5 perc, Windowson ~2,5 perc; a lint (`ruff` + szigoru
`mypy`) 20 masodperc.


## 11. Verseny-, memoria- es processzoridő-vizsgálat (2026-08)

Mérésekkel, nem szemre. Minden szám ugyanazon a gépen készült, a `tests/test_hatekonysag.py`
és a `tests/test_gui_valogatas.py` rögzíti őket ellenőrzésként.

| # | Hiba | Következmény | Bizonyíték |
|---|------|--------------|-----------|
| 27 | A `StateStore.save()` a szótárat a kezelő zárja nélkül járta be | Letöltés közbeni átvizsgálásnál `RuntimeError: dictionary changed size during iteration`, ami a mentő szálat **megölte** – onnantól a futás végéig egyetlen automatikus mentés sem készült | reprodukció: párhuzamos bővítés mellett 100%-ban előjött |
| 28 | Az `_autosave` ciklusa őrizetlen volt | Bármely mentési hiba némán megszüntette a mentéseket | ugyanaz a szál, most naplóz és folytatja |
| 29 | Az állapotfájl `os.replace`-szel cserélődött, nem `atomic_replace`-szel | Windowson egy pillanatnyi zárolás (víruskereső, indexelő) elvesztette a **záró** mentést, ahol már nincs újrapróbálkozás | a beállításfájl már helyesen csinálta – inkonzisztencia |
| 30 | Az `.part` fájl csak `flush()`-t kapott, `fsync`-et nem | A README áramszünetet ígért, de a `flush()` csak az operációs rendszer gyorsítótáráig visz. Mérve: 100 MB kiírása 38 ms `fsync` nélkül, 345 ms vele – hálózati sebesség mellett elenyésző | `os.fsync` a periodikus ürítésben |
| 31 | A `_toggle_files` fájlonként hívta a `set_selected`-et, ami minden hívásnál újraszámolta az összesítőt | **1000 kijelölt sor húszezres listánál 4,4 másodpercre megfagyasztotta a felületet** | mérés: 4394 ms -> 4,6 ms kötegelve (956x) |
| 32 | Az `_update_count` végigjárta a listát | Körönként 0,8 ms 20 000 elemnél, másodpercenként hatszor – az összesítő már tudta a választ | mérés: 0,77 ms/hívás |
| 33 | Az `_on_scanned` kiterjesztésenként hívta az `add_urls`-t (és így a lemezre mentést) | Tíz kiterjesztésnél tíz teljes állapotmentés (~40 MB írás) és húsz végigjárás | mérés: 1309 ms -> 745 ms |
| 34 | Az automatikus mentés fix 3 másodpercenként írta ki a **teljes** listát | 20 000 elemnél mentésenként ~200 ms processzoridő és 4,5 MB írás, vagyis tartósan 6,5% CPU és 1,5 MB/s felesleges lemezírás | a mentés üteme mostantól a lista méretéhez igazodik (3 s -> legfeljebb 30 s); letöltött bájt így sem vész el, mert a haladást a `.part` fájlok hordozzák |
| 35 | `NET_CHUNK` és `FILE_BUFFER`: két név ugyanarra az értékre | ugyanaz a minta, mint a 26. pontban | a `NET_CHUNK` törölve |

| 36 | Az állapotfájl a rendszer szerinti elválasztóval tárolta az útvonalat | Windowson mentett célmappát máshol megnyitva a `pelda.hu\\x\\f.bin` **egyetlen fájlnév** lett: a meglévő fájlok eltűntek, és a program létre is hozta a visszaperjeles nevű másolatukat | mostantól mindenhol `/` az elválasztó, a régi bejegyzéseket betöltéskor alakítjuk át |

Amit **megmértünk, és nem kellett javítani**: a `httpx.iter_bytes()` alapból ~60 KB-os
darabokat ad (5 MB = 84 darab), és kézzel 256 KB-ra összefűzve *lassabb* lett (15,9 ms ->
25,9 ms), ezért a darabolás maradt. A `_run` felügyelő ciklusa `time.sleep` helyett most
`Event.wait`-tel vár, így a Leállítás nem késik egy teljes kört.

## 12. Mérnöki felülvizsgálat: könyvelés, szálbiztonság, fájlkezelés (2026-08)

Ez a kör a *meglévő* kódot vizsgálta végig hibákra, inkonzisztenciákra, valamint memória- és
processzoridő-pazarlásra. Minden állítás mögött futtatott reprodukció vagy mérés áll; az
eredményeket a `tests/test_konyveles.py` (37 ellenőrzés) rögzíti, hogy vissza ne csússzanak.

| # | Hiba | Következmény | Bizonyíték |
|---|------|--------------|-----------|
| 37 | A `recount()` és a `pending()` a szótárat zár és pillanatkép nélkül járta be | Ha egy futó ellenőrzés mellett új átvizsgálás indult, `RuntimeError: dictionary changed size during iteration`. A 27. pontban a *mentésre* ez már ki volt javítva, a másik két bejárásra nem – klasszikus félig elvégzett javítás | reprodukció: bővítő és bejáró szál egymás mellett, mindkét függvény elszállt az első körben. Javítás: közös `snapshot()`, és a felület is ezen keresztül jár |
| 38 | Az összesítő karbantartása négyfelé volt szórva, és nem ugyanazt a szabályt követte | A `recount()` **csak a kipipált** elemeket számolta, a `_set_total`/`_set_done`/`_finish` viszont mindet: a `mark_intact()` után a felület 2 fájlt mutatott 1 helyett, amíg valaki teljes újraszámolást nem kért | mérés: `mark_intact` után `files=2`, `recount()` után `files=1`. Javítás: minden számító mező (`selected`, `total`, `done`, `status`) egyetlen könyvelő függvénypáron megy át, a `recount()` már csak a lista cseréjéhez kell |
| 39 | A `set_selected()` minden hívásnál újraszámolta az egész listát | A 31. pont kötegeléssel *elrejtette* a bajt, de nem szüntette meg: egy sor átpipálása 20 000 elemnél 3,5 ms, a kiterjesztés-szinkron pedig hívásonként kétszer csinálta | mérés: 200 kijelölésváltás **748 ms -> 0,2 ms** (a könyvelés most különbségekből épül) |
| 40 | Az „Átvizsgálás megszakítása” gomb az **épség-ellenőrzést nem** állította le | A README és a todo is azt ígérte, hogy a bejárás utáni lépést is megszakítja; a méretlekérdezés valóban figyelte a jelzést, a `classify_existing()` viszont nem is kapott ilyen paramétert. Nagy listánál a megszakítás után percekig ment még a HEAD-áradat | teszt: megszakítás után 0 kérés megy ki (előtte mind a 4) |
| 41 | Minden fájl **első adagjánál** azonnali `fsync` futott | A `last_flush = 0.0` kezdőértékhez képest a monotonic óra induláskor már bőven 5 fölött jár, tehát az „5 másodpercenként” szabály az első adagra sosem teljesült. Sok kis fájlnál ez fájlonként egy fölösleges lemezre-írás | teszt: `os.fsync` hívások száma egy gyors fájl letöltésénél **1 -> 0** |
| 42 | A `Retry-After` várakozása után jött a saját, exponenciális szünet is | A kiszolgáló kért 30 másodperce után a program még 2-4-8-at várt, a naplóba pedig a *rossz* számot írta ki („2s múlva”, miután 30-at aludt) | javítás: a kért várakozás a `Retryable` kivétellel utazik, és a szünetet egy helyen tartjuk. Teszt: 503 + `Retry-After: 12` -> `wait=12`, közben nem alszik el a szál |
| 43 | Az állapotfájl `version` mezőjét senki nem nézte meg, a `status` mezőt senki nem ellenőrizte | Egy kézzel szerkesztett vagy újabb formátumú fájlból tetszőleges szöveg került a felületre státuszként, a negatív méret pedig elrontotta az összesítőt | teszt: `"status": "kacsa"` -> „várakozik”, `"total": -5` -> 0, `version: 99` -> figyelmeztetés a naplóban, de a beolvasás megtörténik |
| 44 | A `_confirm_overwrites()` `bool`-t adott vissza, a hívó ellenőrizte is – csak épp mindig igaz volt | Holt vezérlési ág: az olvasó azt hiszi, van „mégsem” válasz, pedig nincs | kódelemzés; a visszatérési érték törölve |
| 45 | A felület frissítő hurka egyetlen kivételtől megállt | A `_pump()` a végén ütemezte újra magát: ha egy eseménykezelő hibára futott, a felület **némán befagyott**, miközben a letöltés a háttérben ment tovább | kódelemzés; az újraütemezés mostantól a hibaágon is megtörténik, a hiba pedig a naplóba kerül |
| 46 | A célkönyvtár mezőjébe gépelés futó letöltés közben lecserélte a kezelőt | A `close()` leállította a szálakat: a felhasználó csak annyit látott, hogy a letöltés magától abbamaradt | kódelemzés; futás közben nincs automatikus váltás, az Indításnál pedig naplósor jelzi |
| 47 | Az `exists()` + `stat()` páros mindenhol kétszer kérdezte meg ugyanazt | 20 000 elem visszatöltése 40 000 rendszerhívás 20 000 helyett; ráadásul a két hívás közt a fájl el is tűnhet (verseny) | mérés: **40 000 -> 20 000** `stat`, 290 ms -> 215 ms. Javítás: `disk_size()` |
| 48 | A mentés az egész listát egyetlen sztringgé fűzte, majd a `write_text` még egyszer bájtokká | 20 000 elemnél 22,5 MB pillanatnyi memória egy 4,56 MB-os fájlhoz – épp a nagy listánál, ahol a legkevésbé fér el | mérés (`tracemalloc`): **22,5 MB -> 2,8 MB**, és a mentés *gyorsabb* is lett: **677 ms -> 560 ms** (ezres adagokban; az elemenkénti `json.dump` viszont kétszer lassabb volt, 1577 ms – ezért maradt az adagolás) |
| 49 | A méret-korlátokat karakterben mértük, a konstans bájtban volt (`MAX_HTML_BYTES`, `ROBOTS_MAX_TEXT`) | Többbájtos kódolású oldalnál a valódi korlát a megadott többszöröse lett volna | javítás: `resp.num_bytes_downloaded`, ami a nyers bájtokat számolja |
| 50 | A `robots.txt` döntése minden címnél végignézte az összes szabályt | A leghosszabb minta nyer, tehát a szabályok **egyszeri** rendezésével az első találat már a válasz | a rendezés helyessége 2400 véletlen döntésen egyezik a régi, végigjáró megoldással (`test_konyveles.py` 10. pont) |
| 51 | A találatok csoportosítása (`by_extension()`) minden átvizsgálás végén kétszer futott le | A `matching_extensions()` újra végigjárta az összes címet, pedig a kész csoportok ott voltak | kódelemzés; a felület és a parancssor is a kész csoportokat adja tovább |
| 53 | Minden fájl letöltése előtt lefutott egy `mkdir(parents=True, exist_ok=True)` | Az is rendszerhívás, ha a mappa rég megvan: húszezer fájlnál húszezerszer kérdezzük ugyanazt, holott a mappák száma ennek töredéke – ráadásul 32 szál ugyanarra a mappára | mérés: 2000 fájl 20 mappában, **2002 -> 22** `mkdir`, 24,1 ms -> 10,0 ms. Javítás: `_ensure_dir()` mappánként egyszer |
| 54 | A `load_state()` kétszer járta végig a listát (névütközés-nyilvántartás, majd a lemez állapota) | Fölösleges kör húszezer elemen | egyetlen ciklus lett belőle |
| 55 | A felület indulásakor ütemezett automatikus betöltés időzítője nem volt megjegyezve | Az ablak azonnali bezárásánál megszűnt ablakon futott volna le (`TclError`) | kódelemzés; az időzítő bekerült a bezáráskor visszavontak közé |
| 56 | A „Meglévő fájl" beállítás visszatöltése nem ellenőrizte az értéket | Kézzel szerkesztett beállításfájlból tetszőleges szöveg került a mezőbe, és a mag némán a legóvatosabb ágra esett vissza | kódelemzés; ismeretlen érték helyett a gyári alapérték |
| 52 | A bejárás sora nem szűrte a duplikátumokat: a `visited` csak a **megnyitott** címeket ismerte, a sorba tettét nem | Egy valódi oldalon a menü és a lábléc minden lapon szerepel, tehát ugyanaz a néhány száz cím jön vissza laponként. Mindegyik bekerült a sorba (memória), és mindegyikre lefutott a `robots.txt`-illesztés is – a lapok számával **szorzódva** | mérés: 300 lap, laponként 400 közös hivatkozás -> **40,3 s / 121 800 robots-döntés / 12,0 MB** helyett **15,7 s / 2 200 döntés / 2,2 MB**, ugyanazzal az eredménnyel (300 lap, 1500 fájl). Javítás: `queued` halmaz, és az ismert címet a robots.txt-től sem kérdezzük újra |

Apróságok ugyanebben a körben: az `add_urls()` a címkeszótárat elemenként építette újra
(`(labels or {})` a cikluson belül); a méretlekérdezés után a felület a **teljes** listát
újrarajzolta ahelyett, hogy csak a ténylegesen megtalált méretű sorokat; a `_brief()`
belső névvel volt jelölve, miközben a felület is használja (mostantól `brief()`).

Mérési összefoglaló (20 000 elem, ugyanaz a gép):

| Művelet | Előtte | Utána |
|---|---|---|
| állapot mentése | 677 ms, 22,5 MB csúcsmemória | **560 ms, 2,8 MB** |
| állapot visszatöltése (meglévő fájlokkal) | 290 ms, 40 000 `stat` | **215 ms, 20 000 `stat`** |
| 200 kijelölésváltás | 748 ms | **0,2 ms** |
| fölösleges `fsync` fájlonként | 1 | **0** |
| bejárás 300 lapon, közös menüvel | 40,3 s, 12,0 MB | **15,7 s, 2,2 MB** |
| 2000 fájl célmappája | 2002 `mkdir` | **22 `mkdir`** |

Amit a **Windows-ág fogott meg** ebből a körből: a fölösleges `fsync` javítása után
(41. pont) a `test_hatekonysag.py` „közben az fsync is lefutott" ellenőrzése Windowson,
Python 3.11 alatt elbukott – Linuxon és Windows/3.13-on nem. Ok: a `time.monotonic()`
Windowson **Python 3.12-ig 15,6 ms-onként lép** (3.13-tól QPC-alapú, ~100 ns). A teszt a
`FLUSH_SECONDS = 0.0` beállítással azt kéri, hogy minden darab után legyen ürítés, a
`now - last_flush > 0.0` feltétel viszont egy gyors, helyi fájlnál végig pontosan `0.0`
különbséggel futott, tehát sosem teljesült. A feltétel `>=`-re változott: a nullás ütem így
tényleg „minden darab után" jelentést kap, az 5 másodperces alapérték pedig változatlan.
Durva órát szimulálva (a `monotonic` 15,6 ms-ra kerekítve) a javítás előtt 0, utána 7 `fsync`
futott le ugyanarra a fájlra.

A teljes mátrix zöld: `ruff` + szigorú `mypy`, valamint a tesztcsomag Linuxon és
Windowson, Python 3.11 és 3.13 alatt.

A csomag mostantól **510 ellenőrzés** (a 467 mellé az új `test_konyveles.py` 43 pontja),
`ruff` és szigorú `mypy` továbbra is tisztán fut.

## 13. Hibakeresés, következetesség, korszerűsítés (2.1, 2026-12)

Teljes kódátnézés a mag és a felület minden ágán. A javítások regressziós tesztjei:
`tests/test_javitasok.py` (ablak nélkül, 34 pont) és `tests/test_gui_javitasok.py`
(valódi ablakkal, 19 pont). Mindkettőt a régi kódon is lefuttattuk: a régi mag 15, a régi
felület már az első ponton (`TclError`) elbukik.

**Valódi hibák**

| # | Hiba | Következmény | Javítás |
|---|---|---|---|
| 1 | A `/docs/` cím fájlneve `docs` lett | `--html` mellett a `/docs/a.pdf` nem fért el (ugyanaz a név fájl és mappa is) | perjelre végződő cím → `docs/index.html`, mint a wgetnél |
| 2 | A kezdőlap átirányítása másik gépnévre (`http://pelda.hu` → `https://www.pelda.hu`) | az „azonos domain" szűrő az **összes** hivatkozást eldobta, üres találati lista | az átirányítás célja is saját gépnév; a gépnév kis-/nagybetűre érzéketlen |
| 3 | A 404-es vagy elérhetetlen lap fájlként került a listára | egy biztosan elbukó „letöltendő" sor | csak a nem HTML válasz fájl, a hiba csak naplóüzenet |
| 4 | `image/svg+xml` (és minden `…xml`) lapnak számított | az SVG a „html" csoportba került | csak a `html` tartalomtípus lap |
| 5 | Az állapotfájl `path` mezője lehetett `../…` vagy abszolút út | a célmappával utazó (más gépről jött) állapotfájl a célkönyvtáron **kívül** írhatott felül fájlt | `is_safe_relpath()`; a gyanús utat a címből képezzük újra |
| 6 | Nem szótár bejegyzés vagy rossz típusú mező az állapotfájlban | `AttributeError`, a betöltés elszállt; szám címke a szűrésnél szállt volna el | típusellenőrzés, a hibás bejegyzés kimarad |
| 7 | `StateStore.save`: a „piszkos" jelzés az írás *után* törlődött | az írás alatt érkező változás jelzése elveszett | a jelzés a pillanatkép előtt törlődik, hiba esetén visszaáll |
| 8 | Felület: „abc" a Szálak mezőben | a gombok némán nem csináltak semmit, és **az ablak nem zárult be** (`_save_settings` elszállt) | `_int_setting()` üzenettel; mentéskor a hibás mező helyett a gyári érték |
| 9 | Felület: az átvizsgálás „foglalt" állapota a bejárás végén véget ért | a második átvizsgálás párhuzamosan futott az első ellenőrzésével, és az első vége kiszürkítette a második megszakító gombját | a foglaltság az ellenőrzés végéig tart (`_scan_finished`) |
| 10 | Felület: Enter az URL-mezőben vagy célkönyvtár-gépelés átvizsgálás közben | a `close()` a futó átvizsgálás alól zárta le a HTTP-klienst | átvizsgálás alatt a kezelő nem cserélhető, üzenet jelzi |
| 11 | Felület: a lecserélt kezelő késve érkező eseményei | a régi mappa sorai az új listában; a régi „finished" visszaállította a gombokat | a kezelő eseményei a forrásukkal együtt utaznak, a régieké csak a naplóba kerül |
| 12 | Parancssor: Ctrl+C az átvizsgálás közben | nyomkövetés, mentés nélkül | rendezett kilépés, 130-as kód; `-t`/`-d`/URL ellenőrzése már az argparse-ban |

**Kisebb javítások:** a 206-os válasz `Content-Range` kezdetét is ellenőrizzük. A régi kód
ezt a csonkasági ellenőrzéssel elkapta, de csak két fölösleges újrapróbálkozás után, így a
hibás tartomány most azonnal teljes újratöltést vált ki. A 416-os ág nem nyúl nem létező
`.part`-hoz. Csak az első `<base href>` érvényes. A hivatkozások körüli szóközök levágva. A
robots-minták `re.DOTALL`-lal futnak. A `~` a *Mappa megnyitása* és a *Tallózás* gombnál is
érvényes. A célkönyvtár abszolút úttal kerül a kezelőbe, így a Windows úthossz-korlátja a
valódi útra számol. Az „Egyik sem" válasz a felülírási kérdésben.

**Következetesség:** a User-Agent a valódi projektoldalra mutat (`example.invalid` helyett).
A `HASZNALAT.md` a `letolto_gui.py`-t is felsorolja a szükséges fájlok közt. Az
`inditas.bat` a `requirements.txt`-ből telepít, így a verzió-alsó határ is érvényes. Egy
docstring a már nem létező teljes újraszámolásra hivatkozott. A mélység felső határa
(`MAX_DEPTH`) a felületen és a parancssorban is ugyanaz.

**Korszerűsítés:** `actions/checkout@v5`, `actions/setup-python@v6`; a CI-mátrix felső
Python-verziója 3.14 (classifier is); a ruff az importsorrendet is ellenőrzi (`I`). A verzió
2.1.

A csomag mostantól **563 ellenőrzés** (az 510 mellé a két új szkript 34 + 19 pontja), mind
sikeres Linuxon (Python 3.12, Xvfb); `ruff` és szigorú `mypy` tiszta.

---

## 14. Megbízhatóság rossz körülmények között (2.2, 2026-12)

Újabb teljes átnézés, ezúttal azzal a kérdéssel, mit csinál a program, ha a kiszolgáló, a
hálózat vagy a lemez nem úgy viselkedik, ahogy kellene. A regressziós tesztek:
`tests/test_megbizhatosag.py` (ablak nélkül, 76 pont) és `tests/test_gui_megbizhatosag.py`
(valódi ablakkal, 26 pont). A 2.1-es kódon is lefuttattuk őket: a mag 64 ponton, a felület 13
ponton hibázott, utána az ablakos szkript kivétellel meg is állt.

**Rossz tartalmú fájl keletkezett**

| # | Hiba | Következmény | Javítás |
|---|---|---|---|
| 1 | A `.tar.gz` mellé küldött `Content-Encoding: gzip` | a fájl kicsomagolva került a lemezre, `.tar.gz` néven egy sima tar | az eleve gzip-tömörített fájl bájtjai érintetlenek (`stored_compressed`) |
| 2 | Közben kicserélt fájl folytatása, ha nincs erős ETag, vagy a kiszolgáló nem figyel az `If-Range`-re | két változat darabjai egy fájlban, „kész" állapottal | a méretet, az azonosítót és a dátumot a válaszból is ellenőrizzük (`_part_outdated`) |
| 3 | 202, 204 vagy cím nélküli 3xx válasz | a „később" üzenet vagy egy üres fájl lett a letöltés eredménye | csak a 200, 203 és 206 hordoz fájlt (`HTTP_CONTENT`) |
| 4 | `Content-Range` nélküli 206 | a darab rossz helyre íródhatott | elölről kezdi |
| 5 | Ismert méret, csonka fájl, HEAD-et nem engedő kiszolgáló | a csonka fájl „kész" lett, és a jó méretet is elfelejtette | a korábban igazolt méret dönt (`_trust_unverified`) |

**A letöltés feleslegesen elbukott, vagy elölről kezdődött**

| # | Hiba | Következmény | Javítás |
|---|---|---|---|
| 6 | A kapcsolódás hibája nem számított újrapróbálhatónak | egy rövid hálózatkimaradás alatt az összes sorra kerülő fájl azonnal hibás lett | újrapróbálkozás; a tanúsítvány- és címhiba továbbra is azonnali |
| 7 | A négy kísérlet a teljes fájlra szólt | nagy fájl rossz vonalon sosem készült el, pedig minden kísérlet előrébb jutott | haladásnál a számláló újraindul |
| 8 | Gyenge ETag az `If-Range`-ben | a szabványos kiszolgáló mindig a teljes fájlt küldte, nem volt folytatás | `Last-Modified`, vagy `If-Range` nélküli folytatás ellenőrzéssel |
| 9 | Megszakított felülírás | a `.part` minden indításkor törlődött | megmarad, és folytatódik |
| 10 | `/docs` és `/docs/a.pdf` ugyanazon az oldalon (ugyanígy `x` és `x.part`) | `IsADirectoryError` vagy `FileExistsError` | a mappa megkülönböztető jelet kap |
| 11 | A letöltött fájlt vagy mappát közben törölték | „kész" maradt; újratöltéskor `FileNotFoundError` | `reset_missing`, a mappák ellenőrzése indításonként |
| 12 | Hosszú, nem latin betűs név Linuxon (pl. 95 kínai jel) | `File name too long` | bájtban is korlátozunk |
| 13 | Az első kérések versenye | szálanként külön HTTP-kliens, és csak az utolsó záródott le | egy kliens, zárral |

**Átvizsgálás**

| # | Hiba | Következmény | Javítás |
|---|---|---|---|
| 14 | Egyetlen hibás cím (`http://pelda.hu:port/`) | `InvalidURL`, az egész átvizsgálás eredménye elveszett | kihagyjuk, összesítve naplózzuk |
| 15 | Hibás `<![…` jelölés a 2025 közepe előtti Python-kiadásokon | `AssertionError`, ugyanaz a következmény | a böngészőkhöz hasonlóan továbblép |
| 16 | A csak `<meta>`-ban jelölt iso-8859-2 vagy windows-1250 kódolás | az ékezetes fájlnevek letöltése 404 | a HTML szabvány sorrendje: BOM, fejléc, `<meta>` |
| 17 | BOM a `robots.txt` elején | az első csoport tiltásai elvesztek | a BOM-ot levágjuk |
| 18 | Átmeneti hiba (503, bontott kapcsolat) egy lapon | a lap minden hivatkozása hiányzott a listából | három kísérlet |
| 19 | Bejárt lap a fájlok között is; `http://gep` és `http://gep/` külön; `:80` „másik oldal" | ismétlődő vagy hiányzó sorok | egységes címkezelés (`host_key`) |
| 20 | `mappa\fajl.pdf`, `<frame>`, `<object>`, `<track>` | hiányzó találatok | ezeket is felismerjük |

**Felület, parancssor, indító**

| # | Hiba | Következmény | Javítás |
|---|---|---|---|
| 21 | A megjegyzett „Meglévő fájl" beállítás csak átállítás után hatott | a mező mást mutatott, mint amit a program csinált | a kezelő létrehozásakor is átadjuk; az ellenőrzés is követi |
| 22 | Megszakított ellenőrzés | a meg sem nézett fájlok sérültnek számítottak, és újratöltődtek volna | nincs vizsgálat, nincs ítélet |
| 23 | Újabb *Indítás* letöltés után | minden frissen letöltött fájlra rákérdezett | a munkamenetben letöltöttekre nem kérdez |
| 24 | Elérhetetlen oldal átvizsgálása | kiürült a lista és a kiterjesztés-panel | megmarad, az állapotsor szól |
| 25 | *Korábbi állapot* futó letöltés közben | a lista kicserélődött a szálak alól, hibás összesítő | üzenet, a lista marad |
| 26 | Várakozó fájl pipájának levétele futás közben | mégis letöltődött | a sor következő eleménél ellenőrizzük |
| 27 | Kivétel egy eseménykezelőben | konzol nélkül nyomtalanul eltűnt | a naplóba kerül |
| 28 | CLI: elérhetetlen kezdőlap | 0-s kilépési kód, az ütemezett futtatás „sikeres" | 1-es kód |
| 29 | CLI: `--meglevo újratöltés`; a felületen kivett pipa; `-e "*.pdf"` | nem töltött újra; csendben kihagyta; nem talált semmit | mindhárom azt teszi, amit kértek |
| 30 | `inditas.bat`: a `.venv` alap-Pythonját lecserélték | „nincs internetkapcsolat" hibaüzenet, kiút nélkül | felismeri és újraépíti (Windowson valódi futtatással tesztelve) |
| 31 | Sérült állapotfájl (`Infinity`, nulla jel, 200 000 mély JSON) | a betöltés kivétellel elszállt, a többi bejegyzés is elveszett | csak a hibás bejegyzés marad ki |
| 32 | Jelszó a címben (`http://nev:jelszo@gep/`) | a mappanévbe és a naplófájlba is bekerült | egyikbe sem kerül |

**Korszerűsítés:** `actions/checkout@v7`, `actions/setup-python@v7`. A verzió 2.2.

A csomag mostantól **665 ellenőrzés** 21 szkriptben (az 563 mellé a két új szkript 76 + 26
pontja), mind sikeres Linuxon (Python 3.12, httpx 0.29.0, Xvfb); `ruff` és szigorú `mypy`
tiszta. Windowson eggyel több: ott az `inditas.bat` is lefut egy elrontott `.venv` mellett.
