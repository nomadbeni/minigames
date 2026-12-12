# Utasítás MI-ügynököknek (Claude, Codex, Copilot stb.)

Ez a tároló nyilvános, és minden, ami a `main` ágra kerül, néhány percen belül kint van a GitHub Pages-en (`nomadbeni.github.io/minigames`). Úgy dolgozz, mintha minden sorodat idegenek, köztük gyerekek is olvasnák.

## Mi ez a tároló

- Böngészőben futó, **egyfájlos** HTML játékok és Minecraft építési tervek, magyar nyelven.
- Minden játék a saját mappájában van: `<mappa>/index.html`. Minden CSS és JS ebben az egy fájlban van.
- A startlap (`index.html`) játéklistáját a `tools/build_site.py` generálja a játékok `<head>`-jéből. Kézzel ne szerkeszd a `games-data` blokkot.
- Közzététel: `.github/workflows/pages.yml`, minden push után a `main` ágra.
- A célközönség része: lassan, nem szívesen olvasó, diszlexiás kamaszok. Erről a README ír.

## Kötelező szabályok

### Adatvédelem, nincs adatgyűjtés
- **Nincs hálózati kérés a játékból:** nincs `fetch`, XHR, `sendBeacon`, WebSocket, külső API, analitika, hirdetés, követőpixel, süti.
- **Offline tár (service worker), szűk kivétel:** csak két van, a közös `sw.js` a gyökérben (a startlap regisztrálja) és a Cornhole pontozó saját `sw.js`-e. Mindkettő csak a saját oldal előre felsorolt fájljait tárolja és szolgálja ki, más helyre nem kér és nem küld semmit, új változatra csak a felhasználó jóváhagyásával vált. A közös `sw.js` fájllistáját és verzióját a `tools/build_site.py` írja közzétételkor; a tárolóban a `FILES` és `CACHE` sor üres marad. Játékba ne tegyél service workert és ne regisztrálj; új kivételt csak a tulajdonos engedhet (`POLICY_ALLOW`, `CSP_EXTRA`).
- **Nincs eszközhozzáférés:** kamera, mikrofon, helyzet és vágólap-olvasás nincs.
- **Csak helyi mentés:** állás, rekord és beállítás csak a `localStorage`-ba kerülhet, a játék saját előtagjával (pl. `falbonto-save`). Minden olvasást és írást `try/catch` vesz körül, és a betöltött mentést mezőnként ellenőrizni kell. Sérült mentésnél új játék indul, nem omlik össze.
- **Nincs személyes adat bekérése:** név, e-mail, kor, iskola nem kérhető. Ha a játék nevet kér (pl. ranglistához), az csak helyben tárolódhat.
- **Külső forrás:** a betűtípus elsősorban helyből jön: `<link rel="stylesheet" href="../assets/fonts/fonts.css">` (Fontsource, csak latin + latin-ext, woff2; új betűcsaládot ide tegyél, a licencével együtt). Ha egy betűtípus licencében vagy fájljában e-mail cím van, az nem kerülhet a tárolóba; ilyenkor a Google Fonts (`fonts.googleapis.com`, `fonts.gstatic.com`) használható. Mindig legyen rendszer-tartalék. Külső `<script src>` és más domainről kép vagy hang nem tölthető. A grafika canvasra rajzolt vagy beágyazott `data:` URI, a hang Web Audio.

### Személyes adat és chat-nyomok a tárolóban
- **E-mail cím:** semmilyen fájlban, commit üzenetben, szerzőben vagy commitolóban nem lehet e-mail cím. Az egyetlen megengedett cím:
  `nomadbeni <29810786+nomadbeni@users.noreply.github.com>`.
  Commit előtt: `git config user.name nomadbeni` és `git config user.email 29810786+nomadbeni@users.noreply.github.com`.
- **Linkek:** nem lehet benne chat- vagy munkamenet-link (claude.ai, chatgpt.com, `Claude-Session:`), `utm_` paraméter, belső elérési út, gépnév, IP-cím, token vagy jelszó.
- **Hivatkozás valós személyre:** nincs valós személyre utaló adat (családtag neve, kora, iskolája, egészségi adata). A célközönséget csak általánosan írd le.
- **Commit üzenet:** magyarul írd, és a végén egyetlen MI-jelölő sor álljon:
  ```
  AI-generated: Claude (Anthropic)
  ```
  Ne legyen benne `Co-Authored-By`, se e-mail cím. Más modell a saját nevét írja.

### MI-jelölés
- A README-ben és a startlap láblécében (magyarul és angolul) szerepelnie kell: a tárolóban minden kódot, játékot és leírást teljes egészében MI készített, az ellenőrzést egy másik MI végezte. Ezt nem szabad eltávolítani vagy gyengíteni.
- A licenc MIT (`LICENSE`), ez marad.

### Tartalom
- Gyerekbarát: nincs vér, nincs valós fegyvermárka, nincs szerencsejáték valódi pénzzel, nincs vásárlás az alkalmazáson belül, nincs reklám.
- Nincs védett karakter, márka vagy logó (pl. Mario, Minecraft-figurák, Sonic). A szereplők saját kitalálásúak. A „Minecraft építési terv” csak blokkok és építési lépések leírása, saját rajzzal (nincs Minecraft-logó, -textúra, -betűtípus vagy -figura). Minden tervoldal végén, a startlap láblécében és a README-ben ott a nyilatkozat: „Nem hivatalos Minecraft-termék. Nem a Mojang vagy a Microsoft jóváhagyásával készült, és nem áll kapcsolatban velük.” A `--check` ellenőrzi.
- Nincs `eval` és `new Function`. Felhasználói szöveg HTML-be csak escape-elve kerülhet.

## Új játék vagy módosítás: kötelező elemek

1. Mappa és `index.html` legyen kisbetűs, ékezet nélküli, kötőjeles névvel (`uj-jatek/index.html`).
2. Az oldal `<!doctype html>` és `<html lang="hu">` kezdetű, legyen benne viewport meta (`viewport-fit=cover`), és közvetlenül a `<meta charset>` után a Content-Security-Policy meta. Ezzel a böngésző maga tiltja a más helyre menő kérést. Pontos szövegét a `tools/build_site.py` `CSP` állandója adja (a kivételeket a `CSP_EXTRA`); másold egy meglévő játékból, a `--check` betűre ellenőrzi.
3. A `<head>`-be ezek kellenek:
   ```html
   <title>Játék neve</title>
   <meta name="description" content="Rövid magyar leírás">
   <meta name="games:category" content="jatek">   <!-- vagy: minecraft -->
   <meta name="games:title-en" content="English name">
   <meta name="games:description-en" content="Short English description">
   ```
4. Az oldal tetején kell lennie a vissza gombnak (`class="home-link"`, `href="../index.html"`, felirat: `← Összes játék`), mellette a teljes képernyő gombnak (`class="fs-btn"`, felirat: `⛶ Teljes képernyő`), a kettő egy `class="top-bar"` sávban. A gombhoz tartozó rövid szkript a `</body>` előtt van, a `<head>`-ben pedig a `mobile-web-app-capable` és `apple-mobile-web-app-capable` meta. Mindet egy meglévő játékból másold. (iPhone-on a böngésző nem támogatja a teljes képernyőt, ott a gomb eltűnik; kezdőképernyőre tett oldalként viszont teljes képernyőn fut.)
5. Ha bármit a `hidden` attribútummal rejtesz, kell a `[hidden]{display:none!important}` szabály. Enélkül a `display:grid/flex` felülírja, és a rejtett ablak mindig látszik.
6. Álló telefonra készüljön (kb. 400×860), érintéssel játszható legyen. Oldalirányú görgetés nincs, minden gomb a képernyőn belül marad. Gépen egér vagy billentyű is működjön.
7. A README táblázatába új sor kell a játékkal (magyar leírás).
8. Borítókép a startlap kártyájához: `python3 tools/make_covers.py <mappa>` → `assets/covers/<mappa>.webp` (400×240, 40 KB alatt). Nézd meg a képet; ha üres vagy rossz pillanatot mutat (menü, játék vége), állítsd be a szkript `SHOTS` táblázatában. A `--check` leáll, ha hiányzik. Oldalikont és megosztási metát (`og:*`) ne írj a játékba, ezeket a `build_site.py` teszi be közzétételkor.
9. Ha a játék a közös olvasásfejlesztő rendszert használja (rang, XP, felolvasó súgó), a meglévő játékokból vedd át, ne írj újat.
10. A több játékba bemásolt közös kód (`/* @shared név */ … /* @end név */` közötti blokk, pl. `olvaso-kit`, `terv-nezegeto`) mintapéldánya a `tools/shared/<név>.js`. Ezt javítsd, utána futtasd a `python3 tools/sync_shared.py` parancsot, amely minden játékba bemásolja. A `--check` leáll, ha egy játék blokkja eltér a mintától.
11. Új akciójátékba tedd be a `gamepad` közös blokkot (kontroller: a kar és a gombok billentyűkké fordulnak, menüben a gombok között lép). A játék billentyűzetkezelése maradjon a megszokott: nyilak, szóköz, J/K/L, Escape szünet. Mellé kell a „Hogyan kell?” súgó is: a `window.SUGO` adatlista (érintés, billentyű, kontroller, soronként [jel, rövid szöveg]) és a `sugo` közös blokk; egy meglévő játékból másold, és írd át a játék saját vezérlésére. A `--check` leáll, ha hiányzik.

## Kötelező ellenőrzés commit és push előtt

Mindet futtasd le, és csak akkor pusholj, ha mind átment:

```bash
# 1. Szabályellenőrzés + JS-szintaxis (e-mail, chat-link, hálózati kérés, külső domain,
#    kötelező meta, vissza gomb, [hidden] szabály). A közzététel is ezt futtatja.
python3 tools/build_site.py --check

# 2. Böngészős füstteszt telefonméretben: nincs JS-hiba, nincs tiltott kérés,
#    nincs oldalirányú görgetés, nincs képernyőről lelógó gomb.
python3 tools/smoke_test.py            # vagy: python3 tools/smoke_test.py <mappa> (a teljes képernyő gombot is megnyomja)

# 3. Játékteszt: minden játék gépen és érintéssel, öt féle sérült mentéssel; valódi játékmenetek
#    az olvasós játékokban; a pályagenerátorok több száz pályával. Új olvasós játékhoz írj
#    ide egy rövid jelenetet (SCENARIOS), új generátorhoz vedd fel a generátor-tesztbe.
#    A sokat rajzoló játékokat 4× lassított processzorral is megméri (PERF_GAMES); 30 kép/mp alatt
#    csak figyelmeztet, de nézd meg, és ha kell, könnyíts a játékon (Kepesseg.quality).
python3 tools/play_test.py             # vagy: python3 tools/play_test.py <mappa>, --quick

# 4. A commitok szerzője és üzenete tiszta:
git log origin/main..HEAD --format='%an <%ae> | %cn <%ce>%n%B' \
  | grep -iE '@|claude\.ai|session|co-authored' | grep -v 'users.noreply.github.com'
#    → ennek üresnek kell lennie
```

Ezen felül:
- **Játszd is végig, ne csak töltsd be:** egy Playwright-szkripttel indíts el egy kört, lőj vagy ütközz, veszíts életet, és ellenőrizd, hogy a vége ablak megjelenik, az „Új játék” pedig eltünteti.
- **Nézd meg a képernyőképeket** a `_site/smoke/` mappában.
- **Mentés:** töltsd újra az oldalt játék közben, és nézd meg, hogy a mentés helyesen áll-e vissza. Rontsd el kézzel a `localStorage`-ot, és ellenőrizd, hogy új játék indul.
- **Pályagenerátor:** ha a játék véletlen pályát készít, a generátor csak ellenőrzött (pl. egyértelmű megoldású) pályát adjon vissza, és legyen időkorlátja.

## Mit ne csinálj

- Ne fésüld össze a Dependabot PR-jét úgy, ahogy van (angol commit üzenet, nincs MI-jelölő). Vedd át a frissítést egy saját, magyar commitba: olvasd el a főverziók változásnaplóját, a commit-azonosítót és a verziót megjegyzésben írd be, a Dependabot PR-t pedig zárd le a saját PR-ed linkjével.
- Ne írd át a git előzményeket, és ne force pusholj, hacsak a tulajdonos kifejezetten nem kéri.
- Ne kapcsold ki és ne gyengítsd a `tools/build_site.py` ellenőrzéseit azért, hogy átmenjen a build. Javítsd a játékot.
- Ne tegyél be build-lépést, csomagkezelőt vagy keretrendszert. Minden játék egy önálló HTML fájl marad. Egyetlen, a tulajdonos által engedélyezett kivétel van, lásd lent: „Beágyazott könyvtár”.
- Ne módosíts más játékot, mint amit kértek. Kivétel, ha az ellenőrzés hibát talál benne: akkor javítsd, és írd bele a commit üzenetbe.

## Beágyazott könyvtár (a tulajdonos kivétele)

A **Napszél 3D** (`napszel-3d/`) valódi 3D-hez a Three.js-t használja. A tulajdonos ezt az egy kivételt engedte meg; más játékba ne tegyél könyvtárat.

- A könyvtár a játék HTML fájljába van beágyazva (nincs `<script src>`, nincs build-lépés a közzétételben), és csak azokat a részeket tartalmazza, amelyeket a játék használ (tree-shaking). Hálózati betöltőt (`FileLoader`, `ImageLoader` stb.) nem tartalmaz, a `--check` szabályai rá is érvényesek.
- Licenc: MIT, a teljes szöveg a játék mellett: `napszel-3d/LICENSE-three.txt`. A beágyazott blokk előtti megjegyzés megadja a forrást és a verziót (npm `three@0.170.0`).
- A játék kódja a könyvtárat `window.THREE` néven, `T.` előtaggal használja. Ha új Three.js osztályt használsz, a blokkot újra kell gyártani, a tárolón kívül, egy üres munkamappában:
  ```bash
  npm i three@0.170.0 esbuild@0.24
  # a játék szkriptjéből (a THREE blokk utáni <script>) kigyűjtött T.Osztály nevek:
  echo "export {ACESFilmicToneMapping, BackSide, ...} from 'three';" > entry.js
  npx esbuild entry.js --bundle --minify --format=iife --global-name=THREE --target=chrome80 --outfile=three-sub.js
  ```
  Utána a `three-sub.js`-ből vedd ki a `window.__THREE__` jelölőt beállító részt (`typeof window<"u"&&(window.__THREE__?…:window.__THREE__=…);`), mert a játékteszt nem enged `__` kezdetű globálist, és cseréld le vele a régi blokkot. Ellenőrizd, hogy a `--check` a blokkra sem talál tiltott mintát.
- Ahol nincs WebGL, a játék ezt kiírja, és a 2D-s Napszélre (`napszel/`) mutat; ezt a játékteszt is ellenőrzi.
