# Ändringar och läge

## 2026-12-16 — realtidsklocka DS3231 (steg 3)

- Ny `firmware/ds3231.py`. DS3231 sitter på I2C 0x68 (SDA 8, SCL 9) och SQW på GPIO 4, och har ett eget knappcellsbatteri.
- Vid start ställs ESP32:ns klocka från DS3231, så tidsstämplarna stämmer utan WiFi och efter strömavbrott. Har DS3231 tappat tiden (OSF-flaggan) väntar kortet på NTP som förut.
- När NTP svarar skrivs tiden till DS3231, vid start och sedan en gång per dygn. DS3231 går i UTC.
- Larm på SQW (väckning ur djupsömn, steg 4) finns som funktioner men anropas inte än.
- `main.py`: ny nyckel `"ds3231"` i DEFAULTS. Makefile och därmed `kortet.py wifi` laddar upp den nya filen. 5 nya tester, 34 totalt.

## 2026-12-16 — bojens strömförbrukning i mätdatan (uppgift 10)

**Kort sagt:** varje mätning får tre nya fält från strömmätaren INA260 på
12 V-matningen: `v` (spänning, V), `ma_vila` (ström medan kortet väntade, mA)
och `ma` (ström under mätningen, givarna varma, mA). Varje värde är ett
medel av fem avläsningar under en halv sekund, eftersom WiFi ger korta toppar.
Telegraf sparar fälten utan ändring. Dashboarden visar dem inte än.

Handmätt 2026-12-16 utan USB: 12,1 V, ca 57 mA i vila, toppar 93 mA (#165).

`batt` är oförändrad, ett fast tal ur config. INA260:s spänning är matningen,
som i labbet är ett nätaggregat och inte ett batteri. Att låta `batt` ta den
skulle ge larm för lågt batteri (under 12,4 V) i varje cykel.

| Fil | Ändring | Påverkar körningen? |
|---|---|---|
| `firmware/power.py` | **Ny.** Läser INA260, räknar om registren, lägger fälten i nyttolasten | Ja |
| `firmware/main.py` | Läser strömmen före cykeln (vila) och efter uppvärmningen (mätning) | Ja |
| `firmware/web.py` | Spänning och ström på webbsidan | Ja |
| `firmware/test_firmware.py` | Tester för omräkningen och fälten | Nej |
| `Makefile` | `power.py` i fillistan | Ja |

## 2026-12-16 — ny kod över WiFi (WebREPL)

**Kort sagt:** efter `kortet.py webrepl` en gång med kabeln skickas ny
firmware över WiFi med `kortet.py wifi`. Lösenordet ligger bara på kortet.
WebREPL är okrypterat och är tänkt för prototypen på vår egen hotspot.

| Fil | Ändring | Påverkar körningen? |
|---|---|---|
| `firmware/boot.py` | **Ny.** Ansluter WiFi och startar WebREPL före `main.py`, om `webrepl_cfg.py` finns på kortet | Ja, kopierad till kortet |
| `Makefile` | `boot.py` med i fillistan för `make esp32` och `kortet.py kopiera` | Ja |
| `laptop/kortet.py` | Nya `webrepl` och `wifi`, bara standardbiblioteket | Nej, fristående |
| `firmware/README.md` | Avsnittet "Uppdatera över WiFi" | Nej |

## 2026-12-09 — nattläge utan nätverk

**Kort sagt:** `kortet.py natt` ställer kortet i offlineläge: mätning var N:e
sekund (förval 300), inget nätverk, allt sparas på kortet. `kortet.py hamta`
laddar ner mätningarna som CSV för Excel, med riktiga klockslag.

Kortet har ingen klocka som överlever strömavbrott. Offline ställer det därför
klockan på 2000-01-01 00:00:00 vid start, och `natt` noterar den riktiga tiden
när USB-kabeln dras ur (filen `Dokument/LIMNA-data/natt-start.json`).
`hamta` räknar start + tid sedan start. Tappar kortet strömmen under natten
börjar klockan om och mätningarna efter det får ingen tid i filen.

| Fil | Ändring | Påverkar körningen? |
|---|---|---|
| `firmware/main.py` | `"offline": true`: ingen WiFi, ingen sändning, ingen webbsida, mäter utan NTP | Ja, kopierad till kortet |
| `laptop/kortet.py` | Nya `natt` och `hamta` | Nej, fristående |

En vanlig omstart (`logg`, RESET-knappen) behåller klockan. Bara strömavbrott
nollställer den. Provat 2026-12-09.

## 2026-12-09 — webbsida för mobilen och valbart mätintervall

**Kort sagt:** kortet visar de fem senaste mätningarna med tid på en webbsida,
`http://limna.local` eller kortets IP-adress, för den som sitter på samma nät,
till exempel mobilens hotspot. `kortet.py config` frågar nu efter mätintervallet.

| Fil | Ändring | Påverkar körningen? |
|---|---|---|
| `firmware/web.py` | **Ny.** Sidan och en enkel webbserver på port 80 som svarar medan kortet väntar | Ja, kopierad till kortet |
| `firmware/main.py` | Lämnar varje mätning till sidan efter att den sparats i bufferten. `"web": false` stänger av sidan | Ja |
| `firmware/net.py` | Sätter värdnamnet `limna` så att sidan nås på `limna.local` | Ja |
| `laptop/kortet.py` | `config` frågar efter mätintervall. Under 30 s sänks uppvärmningen till 2 s | Nej, fristående |
| `Makefile` | `firmware/web.py` med i listan som kopieras till kortet | Nej |
| `firmware/test_firmware.py` | Tre tester av sidan | Nej |

Webbsidan är ett provhjälpmedel, inte bojens länk till bonden. Den håller
kortet vaket, vilket inte går ihop med djup sömn i steg 4.

**2 s uppvärmning är bara ärligt så länge givarna har 12 V hela tiden**, som nu
utan MOSFET. Med 10 s intervall och utan MQTT-mottagare växer bufferten med
ca 1,6 MB per dygn och rensas inte, eftersom osända rader aldrig raderas.
Det räcker för provkörningar på timmar till några dagar, inte för veckor.

## 2026-12-09 — första provet mot riktig givare: skräpbytes före svaret

**Kort sagt:** grumlighetsgivaren svarar på bussen, och dess fabriksadress är
**50**. Före svaret kom några skräpbytes, mest ett eko av vår egen fråga när
RS485-kortet byter riktning. Det gav "fel" i `scan` på adress 1 och 2 fast
ingen givare fanns där. `modbus.py` letar nu upp det riktiga svaret med hjälp
av kontrollsumman.

| Fil | Ändring | Påverkar körningen? |
|---|---|---|
| `firmware/modbus.py` | Nya `find_reply()` och `reply_start()`. `RTUBus` läser tills ett svar med rätt adress och giltig CRC hittas, eller tiden går ut. Bara brus räknas som tyst | Ja, kopierad till kortet |
| `firmware/test_firmware.py` | Fem tester med de bytes kortet faktiskt tog emot | Nej |

Grumlighetsgivaren flyttades samma dag från 50 till adress 2, bekräftat med
`scan`.

Uppmätt samma dag: RS485-kortet har inbyggt 120 ohm mellan A och B, 12 V
mellan W-1 och W-2, ingen 12 V på A eller B, 3,3 V på kortets VCC.

Kvar att veta: ett skrivsvar (adressbyte) är ett eko av frågan, så ett eko av
vår egen fråga kan i värsta fall tas för ett svar. `kortet.py adress` skannar
därför alltid efteråt och bekräftar bara om givaren svarar på den nya adressen.


## 2026-11-30 — RS485-kortet med RSE, och verktyg för Windows

**Kort sagt:** sensorkoden ligger på ESP32-kortet, men inga givare är inkopplade
än. Mätlogiken, registerkartan och nyttolasten är oförändrade.

### Ändrat i koden

| Fil | Ändring | Påverkar körningen? |
|---|---|---|
| `firmware/modbus.py` | Kommentarer: RSE går till GPIO 16, GPIO 15 är okopplad | Nej |
| `firmware/main.py` | En kommentar: `"fake"` gäller tills bussen är inkopplad | Nej |
| `firmware/fakebus.py` | En kommentar, samma sak | Nej |
| `firmware/README.md` | RSE-kopplingen, kontrollmätning, läget för steg 1, hänvisning till `kortet.py` | Nej |
| `laptop/kortet.py` | **Ny.** Sköter kortet över USB, skriven för Windows men utan Windows-beroenden | Nej, fristående |

`Makefile` är inte ändrad. `make esp32` och övriga mål fungerar som förut.

### Koppling mellan ESP32 och RS485-kortet

| ESP32 | RS485-kortet |
|---|---|
| GPIO 17 | DI |
| GPIO 18 | RO |
| GPIO 16 | RSE |
| GPIO 15 | okopplad |
| 3V3 / GND | VCC / GND |

### Så används `laptop/kortet.py`

Installera en gång: `pip install mpremote esptool`. Kör sedan i `laptop/`
(`python3` på Mac):

    python kortet.py port       visa vilken port kortet sitter på
    python kortet.py backup     kopiera hela flashminnet till en fil
    python kortet.py flash      RADERA kortet och installera MicroPython
    python kortet.py kopiera    lägg in firmwaren
    python kortet.py config     skriv in WiFi, bara på kortet
    python kortet.py scan       se vem som svarar på bussen
    python kortet.py adress     flytta grumlighetsgivaren till adress 2
    python kortet.py las        läs båda givarna, utan WiFi
    python kortet.py logg       starta om och visa utskriften

### Provat

- Firmwarens 14 tester går igenom (Python 3.13, Windows).
- MicroPython 1.29.0 flashat och verifierat: 32 MB flash, 16,6 MB fritt RAM.
- Alla 8 filer på kortet är identiska med repots (SHA-256).
- `kortet.py`: `port`, `flash`, `kopiera` och `scan` körda mot kortet.
- `adress` och `las` körda bara mot en simulerad buss. `adress` vägrade skriva
  när flera givare eller fel givare svarade.

### Inte provat

- Bussen mot riktiga givare. `scan` utan bekräftad inkoppling gav bara korta
  slumpmässiga byte, även från en adress där ingen givare finns. Det är inte
  ett svar från en givare.
- `kortet.py` på Mac, och kommandona `backup`, `config` och `logg` mot kortet.
- Att RSE-stiftet verkligen är DE och RE ihop. Mät mot ben 2 och 3 på SP3485.
- Uppvärmningstid, strömförbrukning och grumlighetsgivarens fabriksadress
  (1 eller 50).

### Nästa steg

1. Koppla in allt utom pH-givarens A och B. Kör `config`, sedan `adress`.
   Skriv upp vilken fabriksadress grumlighetsgivaren hade.
2. Bryt 12 V, koppla in pH-givaren, slå på, vänta 30 s och kör `las`.
3. Kör `logg` och kontrollera att hela mätcykeln går med `"bus": "rtu"`.
4. Mät uppvärmningstiden.
