# Átnézés – 2026. december 31.

- **Branch:** `claude/atnezes-2026-12-31` (a `main` 8e170af állapotából). PR nincs, semmi nincs beolvasztva.
- **Verzió:** 2.1 → 2.2
- **Röviden:** jó hálózaton, szabványosan viselkedő oldallal a program jól működött. A hibák akkor jöttek elő, amikor a kiszolgáló, a hálózat vagy a lemez nem úgy viselkedett, ahogy kellene. A legfontosabbak: bizonyos esetekben hibás tartalmú fájl lett „kész", egy rövid hálózatkimaradás alatt minden fájl azonnal hibásnak számított, és egyetlen elrontott hivatkozás az egész átvizsgálást elvitte. A lenti hibákat előidéztem a régi kódon, javítottam, és teszt is került hozzájuk.

A változtatásokat így tudod egyben megnézni:
`https://github.com/manszabi/web_downloader/compare/main...claude/atnezes-2026-12-31`

---

## 1. Javított hibák

### Rossz tartalmú fájl keletkezett

| # | Mi volt a baj | Mikor jön elő | Javítás |
|---|---|---|---|
| 1 | **A `.tar.gz` fájl kicsomagolva került a lemezre**, a neve viszont `.tar.gz` maradt, így semmi sem nyitotta meg | Ha a kiszolgáló a `.gz`, `.tgz` vagy `.svgz` fájl mellé `Content-Encoding: gzip` fejlécet is küld. Ez elég gyakori beállítás. | Az ilyen fájl bájtjait érintetlenül menti. |
| 2 | **Két változat darabjai álltak össze egy fájllá**, „kész" állapottal | Ha a fájl a szünet alatt megváltozott a szerveren, és a kiszolgáló nem ad erős azonosítót, vagy nem figyel rá. | A méretet, az azonosítót és a dátumot is ellenőrzi; eltérésnél elölről kezdi. |
| 3 | „Később próbáld" üzenet vagy üres fájl lett a letöltés eredménye | 202, 204 vagy cím nélküli átirányítás esetén. | Ezek hibának számítanak. |
| 4 | A csonka fájlt épnek vette, és a jó méretet is elfelejtette | Ha a méretet már ismerte, de a kiszolgáló a HEAD kérést nem engedi. | A korábban igazolt méret dönt. |
| 5 | A folytatás rossz helyre íródhatott | Ha a kiszolgáló nem mondja meg, honnan való a küldött darab. | Elölről kezdi. |

### A letöltés feleslegesen elbukott vagy elölről kezdődött

| # | Mi volt a baj | Mikor jön elő | Javítás |
|---|---|---|---|
| 6 | **Rövid hálózatkimaradás alatt minden sorra kerülő fájl azonnal hibás lett** | A kapcsolódás hibáját a program nem próbálta újra, csak a már futó letöltés megszakadását. | Ezt is újrapróbálja. A hibás tanúsítvány és a hibás cím továbbra is azonnali hiba. |
| 7 | **Nagy fájl rossz vonalon sosem készült el** | A négy kísérlet az egész fájlra szólt, akkor is, ha mindegyik előrébb jutott. | Amíg halad, próbálkozik tovább. |
| 8 | A folytatás mindig elölről kezdte | „Gyenge" azonosítót küldő kiszolgálónál (például nginx tömörítéssel). | Dátum alapján folytat, ellenőrzéssel. |
| 9 | A megszakított felülírás minden indításkor nulláról indult | Ha egy meglévő fájl újratöltését félbehagytad. | Folytatja. |
| 10 | `IsADirectoryError` / `FileExistsError` | Ha egy oldalon `/docs` és `/docs/a.pdf` is van: ugyanazon a néven fájl és mappa is kellene. | A mappa megkülönböztető jelet kap. |
| 11 | „Kész" maradt az, ami már nincs meg; az újratöltése hibával leállt | Ha a letöltött fájlt vagy mappát közben törölted vagy áthelyezted. | Észreveszi, és újra letölti. |
| 12 | „File name too long" | Linuxon, hosszú, nem latin betűs (kínai, cirill) fájlnévnél. | Bájtban is korlátozza a név hosszát. |
| 13 | Szálanként külön HTTP-kliens indult, és csak egy záródott le | Több szálnál, az első kéréseknél. | Egyetlen közös kliens. |

### Átvizsgálás

| # | Mi volt a baj | Mikor jön elő | Javítás |
|---|---|---|---|
| 14 | **Egyetlen hibás hivatkozás miatt az egész átvizsgálás elszállt** | Például `http://pelda.hu:port/x.pdf` a lapon. | Kihagyja, és a naplóban összesítve jelzi. |
| 15 | Ugyanez egy elrontott HTML-jelöléstől | `<![…` a lapon, a 2025 közepe előtti Pythonokkal. A 3.11 és a 3.12 utolsó windowsos telepítője is ilyen. | Továbblép, ahogy a böngészők. |
| 16 | Az ékezetes nevű fájlok letöltése 404 lett | Régebbi magyar oldalakon, ahol a kódolást (iso-8859-2, windows-1250) csak a lap `<meta>` sora jelzi. | A kódolást a HTML szabvány szerint állapítja meg. |
| 17 | A `robots.txt` első csoportjának tiltásai elvesztek | Ha a fájlt Jegyzettömbbel, BOM-mal mentették. | A BOM-ot levágja. |
| 18 | Hiányoztak egy lap hivatkozásai | Ha a kiszolgáló pont annál a lapnál adott átmeneti hibát (503, bontott kapcsolat). | Háromszor próbálja. |
| 19 | Ismétlődő sorok, vagy „másik domainnek" vett saját oldal | `http://gep` és `http://gep/`, kiírt `:80` vagy `:443`, felhasználónév a címben. | Egységes címkezelés. |
| 20 | Hiányzó találatok | `mappa\fajl.pdf` alakú hivatkozás, `<frame>`, `<object>`, `<track>`. | Ezeket is felismeri. |

### Felület

| # | Mi volt a baj | Mikor jön elő | Javítás |
|---|---|---|---|
| 21 | **A megjegyzett „Meglévő fájl" beállítás nem érvényesült** | Indítás után, amíg kézzel át nem állítottad. A mező „újratöltés"-t vagy „kihagyás"-t mutatott, a program méret-ellenőrzést végzett. | Rögtön érvényes, az ellenőrzés is követi. |
| 22 | A meg sem nézett fájlok sérültnek számítottak | Ha az átvizsgálás utáni ellenőrzést megszakítottad. | Amit nem nézett meg, arról nem mond ítéletet. |
| 23 | Minden frissen letöltött fájlra rákérdezett | Ha a letöltés után újra megnyomtad az Indítást (például egy hibás fájl miatt). | Amit ebben a munkamenetben töltött le, arra nem kérdez. |
| 24 | Kiürült a lista és a kiterjesztés-panel | Elérhetetlen vagy elgépelt cím átvizsgálásakor. | A lista megmarad, az állapotsor megmondja, mi történt. |
| 25 | Összekeveredett lista és hibás összesítő | Ha futó letöltés közben nyomtad meg a *Korábbi állapot* gombot. | Szól, hogy előbb állítsd le a letöltést. |
| 26 | A kivett pipájú fájl mégis letöltődött | Ha már sorban állt, amikor kivetted a pipáját. | Sorra kerüléskor ellenőrzi. |
| 27 | Egy váratlan hiba nyomtalanul eltűnt | Konzolablak nélkül indítva. | A naplóba és a felület naplóablakába kerül. |

### Parancssor, indító, biztonság

| # | Mi volt a baj | Mikor jön elő | Javítás |
|---|---|---|---|
| 28 | **0-s („rendben") kilépési kód egy elérhetetlen oldalra** | Ütemezett futtatásnál: egy megszűnt címre évekig „sikeres" lett volna. | 1-es kód és hibaüzenet. |
| 29 | A `--meglevo újratöltés` nem töltött újra semmit; a felületen kivett pipájú fájlt csendben kihagyta; az `-e "*.pdf"` nem talált semmit | Parancssorból. | Mindhárom azt teszi, amit kértél. |
| 30 | Az `inditas.bat` „nincs internetkapcsolat" hibával megállt | Ha a Pythont frissítetted vagy eltávolítottad: a `.venv` ilyenkor használhatatlan. Csak a mappa kézi törlése segített. | Felismeri, és újraépíti. |
| 31 | A teljes mentett lista elveszett | Egyetlen sérült bejegyzéstől az állapotfájlban. | Csak a hibás bejegyzés marad ki. |
| 32 | A címbe írt jelszó a mappanévbe és a naplófájlba is bekerült | `http://nev:jelszo@gep/…` alakú címnél. | Egyikbe sem kerül. A régebbi naplókban és mappanevekben benne maradhatott. |

---

## 2. Viselkedésváltozások – ezekre figyelj

- **Nézd meg a „Meglévő fájl" mezőt az első indítás előtt.** Eddig a mentett érték nem hatott, mostantól igen. Ha *újratöltés*-en maradt, a program kérdés nélkül mindent újra letölt.
- *Kihagyás* módban a program a meglévő fájlok méretét sem kérdezi le a szervertől.
- A parancssori mód 1-es kóddal lép ki, ha a kezdőoldal nem érhető el. Ha ütemezett feladatból futtatod, ez hibaként jelenhet meg.
- Megszakadó kapcsolatnál a program hosszabban próbálkozik, mint eddig. A *Leállítás* közben is működik.
- Ahol egy oldalon ugyanaz a név fájlként és mappaként is szerepel, ott a mappa neve kap egy utótagot (például `docs_817c3bce`).
- Fájlba irányított kimenetben nincs többé haladássor, csak a naplósorok.
- Letöltés után az állapotsor megmondja, hány fájl kész, hibás vagy van hátra.

## 3. Modernizálás, rendbetétel

- GitHub Actions: `checkout@v7`, `setup-python@v7`.
- Az `inditas.bat` a kilépési kódot egyenlőségre vizsgálja, így egy összeomló Pythont sem néz sikernek. Kipróbálva szóközös, zárójeles mappanévből is.
- A README, a HASZNALAT.md és a tesztjegyzőkönyv (14. fejezet) a mostani működést írja le; a három „Meglévő fájl" mód eddig sehol nem volt elmagyarázva.
- 102 új ellenőrzés két új szkriptben, plusz egy csak Windowson futó az indítóhoz.

## 4. Amit nem változtattam meg, de érdemes eldöntened

1. **Két példány ugyanazon a célmappán** felülírja egymás állapotát és `.part` fájljait. Egy zárfájl megoldaná; most csak a dokumentáció figyelmeztet rá.
2. **A célmappa átírása átvizsgálás után eldobja a listát** (az új mappa állapota töltődik be). Lehetne úgy is, hogy a találatok átkerülnek az új mappához.
3. **A mélységhatáron túli lapok fájlként, kipipálva kerülnek a listára**, ha nincs kiterjesztésük, vagy `.php` a végük. Így nem veszik el semmi, de sok fölösleges sor lehet.
4. **Fájlnév a kiszolgálótól:** a `letoltes.php?id=5` alakú címeknél a valódi nevet a `Content-Disposition` fejléc mondaná meg. A program ezt nem használja.
5. **`srcset` és CSS-képek:** ezeket az átvizsgálás nem gyűjti be.
6. **Méretlekérdezés HEAD nélkül:** ahol a kiszolgáló a HEAD-et tiltja, a méret ismeretlen marad. Egy egybájtos GET kérés helyettesíthetné.
7. **Futó letöltés közben kipipált új fájlok** csak a következő Indításkor kerülnek sorra.

---

## 5. Ellenőrzés

| Mit | Eredmény |
|---|---|
| Teljes tesztkészlet, 21 szkript, 665 ellenőrzés | rendben, Linuxon, Python 3.12, httpx 0.29.0 |
| Az új tesztek a régi kódon | a mag 64, a felület 13 ponton elbukik, tehát valóban a javított hibákat fogják |
| ruff, szigorú mypy | hibátlan |
| `inditas.bat` | Wine alatt: eltűnt alap-Python, félbemaradt `.venv`, első és második indítás |
| Hibás HTML régi Pythonnal | 3.11.9 és 3.12.10 alatt is lefuttatva |
| GitHub CI (Linux + Windows, Python 3.11 és 3.14) | a feltöltés után fut le, az eredménye a branch mellett látszik |

**Amit nem tudtam kipróbálni:** valódi Windowson a kézi használatot, valódi weboldalakat (a tesztek saját, szándékosan rosszul viselkedő kiszolgálóval mennek), és a több gigabájtos letöltést.
