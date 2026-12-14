# LAN Commander (`lc`)

Textové rozhraní ve stylu Midnight Commanderu pro správu zařízení v lokální síti:
**Shelly** (Gen1–Gen4), **Tasmota**, **WLED**, **ESPHome**, **MikroTik** (RouterOS 6 i 7), **OpenWrt**,
**UniFi** (Network controller), **Hikvision** (kamery, NVR, DVR), síťové **tiskárny** (SNMP Printer-MIB) a obecně
cokoli s **SNMP** (switche, UPS, NAS).

![Přehled zařízení](docs/prehled.svg)

<details>
<summary>Další ukázky: detail MikroTiku, filtr typů, připojení klienti, náhled kamery</summary>

![Detail MikroTiku s rozhraními](docs/mikrotik.svg)
![Filtr typů zařízení (F4)](docs/filtr.svg)
![Připojení klienti UniFi (k)](docs/klienti.svg)
![Náhled kamery v terminálu (i)](docs/kamera.svg)

</details>

Ukázky jsou z demo režimu (`./lc.sh --demo`) s falešnými zařízeními; vygeneruje je
`tools/make_screenshots.py`.

- **Levý panel:** všechna zařízení v jednom seznamu (typ, název, stav, zátěž = příkon / CPU, model, verze FW, adresa)
- **Spodní panel** (klávesou `l` lze přesunout vpravo): detail zařízení a jeho položky – u Shelly a Tasmoty
  výstupy, rolety, elektroměry a čidla, u WLED segmenty, u ESPHome entity, u MikroTiku/OpenWrt/SNMP rozhraní
  (stav, rychlost RX/TX, IPv4, komentář), u UniFi spravované AP a switche, u Hikvision kanály/kamery a disky,
  u UPS baterie, u tiskáren náplně a zásobníky papíru
- **Spodní lišta:** F-klávesy (lze na ně i klikat myší) a příkazová řádka pro přímé příkazy daného typu zařízení

## Spuštění

Linux / macOS:

```bash
./lc.sh                   # při prvním spuštění si sám vytvoří .venv a nainstaluje závislosti
./lc.sh --demo            # vyzkoušení na falešných zařízeních (všechny podporované typy)
```

Konfigurace a uložená hesla jsou v `~/.config/lc/config.json`.

Windows (potřebuje Python 3.10+ z python.org; nejlépe ve Windows Terminalu – klasická konzole
nemusí správně zobrazit barvy a rámečky):

```bat
run.bat                   :: při prvním spuštění si sám vytvoří .venv-win a nainstaluje závislosti
run.bat --demo            :: vyzkoušení na falešných zařízeních
run.bat --host 192.168.1.50
```

Na Windows se síťová rozhraní, brána a ARP tabulka zjišťují přes PowerShell a `arp -a`; aktivní hledání
DHCP serverů v analýze sítě neproběhne (port 68 drží DHCP klient Windows).

Příkaz `lc` lze nalinkovat do PATH: `ln -s "$PWD/lc.sh" ~/.local/bin/lc` (spustit v adresáři projektu).

Potřebuje Python 3.10+ a Linux / macOS / Windows; závislosti: textual, httpx, zeroconf, pillow.

## Použití

```bash
lc                              # začne s prázdným seznamem a nabídne dialog Přidat s předvyplněnou sítí
                                #   (lokální, nebo naposledy použitou) - lze ji přepsat na jinou, např. přes VPN
lc --scan                       # rovnou hledat v síti bez dotazu
lc --last                       # načte zařízení z minulého spuštění (bez hledání; s --scan i hledá)
lc --type mikrotik,openwrt              # zobrazit jen tyto typy (v aplikaci F4)
lc --subnet 192.168.1.0/24      # hledat v konkrétní podsíti
lc --host 192.168.1.50          # přidat zařízení ručně - typ se rozpozná sám
lc --host tasmota:192.168.1.60  # ... nebo s vynuceným typem (shelly:, tasmota:, wled:, esphome:, mikrotik:,
                                #     openwrt:, unifi:, hikvision:, printer:, snmp:)
lc --host api://192.168.88.1    # MikroTik přes API (api://, api-ssl://, http://, https://)
lc --host 192.168.1.0/24        # prohledat celou síť (jen tuto, bez mDNS sousedů odjinud)
```

**Hledání (F3):** nejdřív se zeptá, které sítě prohledat (předvyplněné uložené nebo místní; přes VPN zadejte
vzdálenou síť, např. `10.8.0.0/24, 192.168.50.0/24` – zadané sítě se uloží pro příště). Pak scan na porty 80
(Shelly, Tasmota, WLED, Hikvision, ESPHome, OpenWrt – typ se ověří dotazem), 443/8443 (UniFi), 8291 a 8728 (MikroTik) a SNMP
dotaz na zbylé adresy (co má Printer-MIB, je tiskárna). Otevřený port Winboxu (8291) nestačí – MikroTik se
ověří dotazem; jen Winbox bez API a webu se přidá podle portu, a to jen pokud adresa nemá tiskové porty 631 / 9100. Jen v místní síti navíc mDNS (Shelly, WLED, ESPHome), SADP (Hikvision – najde i neaktivované kamery
a kamery s IP mimo naši síť) a MNDP (MikroTik Neighbor Discovery
– najde i routery bez IP v naší síti); přes VPN tyto vysílání neprojdou.

## Klávesy

| Klávesa | Akce |
|---|---|
| **F1** / `?` | nápověda |
| **F2** | přejmenovat zařízení; v detailu výstup (Shelly, Tasmota) / komentář rozhraní (MikroTik) |
| **F3** / Ctrl+F | hledat zařízení v síti |
| `n` | nastavení sítě: DHCP / statická IP (MikroTik: na vybraném rozhraní) |
| **F5** / `u` | aktualizace firmwaru (dostupné verze se zjistí samy po přihlášení k zařízení; F5 bez známé verze zkontroluje znovu); u MikroTiku s aktuálním RouterOS upgrade RouterBOOT a restart |
| **F6** / Ctrl+R | obnovit stav |
| **F7** | přidat zařízení podle IP (typ se rozpozná; když neodpovídá, nabídne výběr typu), nebo celou síť `192.168.1.0/24` – prohledá ji a přidá nalezená zařízení; víc položek oddělte čárkou |
| **F8** / Delete | odebrat ze seznamu |
| **F9** | menu se všemi akcemi, mj. kanál aktualizací a upgrade RouterBOOT (MikroTik), najít zařízení (UniFi), surová data |
| **F10** / `q` / Ctrl+C | konec (některé terminály si F10 berou pro své menu) |
| Tab, Esc | přepnout panel / zpět do seznamu |
| Enter | seznam → detail; v detailu přepnout výstup / zapnout-vypnout rozhraní |
| Mezerník, `+` / `-` | přepnout / zapnout / vypnout (v seznamu: všechny výstupy zařízení) |
| `o` / `c` / `s` | roleta otevřít / zavřít / stop |
| Insert / Ctrl+T, `*`, Ctrl+U | označit / invertovat / zrušit označení (akce pak platí pro všechna označená) |
| `r` | restart (UniFi v detailu: restart vybraného AP / switche) |
| `p` | přihlašovací údaje – fungující údaje se samy zkusí i na zařízeních stejného typu, která přihlášení odmítají (každá kombinace jen jednou) |
| `v` | surová data zařízení / položky (JSON) |
| `l` | rozložení: detail dole / vpravo |
| **F4** / `t` | filtr typů zařízení – lze zaškrtnout víc typů (mezerník = zaškrtnout, `a` nebo tlačítko [ Vše ] / [ Nic ] = zaškrtnout vše / nic, Enter = použít); u každého typu je počet zařízení; akce i označení platí jen pro zobrazená |
| `a` | analýza sítě (viz níže) |
| `i` | náhled kamery v terminálu (viz níže) |
| `k` | připojení klienti – UniFi, MikroTik, OpenWrt (viz níže) |
| `P` | porty switche / brány UniFi – provoz, PoE, co je připojené (viz níže) |
| `:` | příkazová řádka (viz níže) |

Příkazová řádka podle typu vybraného zařízení:

- **Shelly** Gen2+: `Switch.Set {"id":0,"on":true}`, Gen1: `/relay/0?turn=on`
- **Tasmota:** příkazy konzole, např. `Power1 TOGGLE`, `Status 8`, `Backlog Power1 ON; Delay 50; Power1 OFF`
- **MikroTik:** jako terminál RouterOS, např. `/ip address print`, `/interface set .id=*1 comment=WAN`
- **WLED:** JSON stavu, např. `{"on":true,"bri":128}`, nebo `/json/info`
- **ESPHome:** `POST /light/garage_light/turn_on`, `GET /sensor/temperature`
- **OpenWrt:** ubus, např. `system board`, `network.interface.lan status`
- **Hikvision:** ISAPI, např. `GET /ISAPI/System/status`, `PUT /ISAPI/System/reboot`
- **UniFi:** `GET /api/s/default/stat/health`, `POST /api/s/default/cmd/devmgr {"cmd":"…"}`
- **SNMP, tiskárna:** `get 1.3.6.1.2.1.1.1.0`, `walk 1.3.6.1.2.1.2.2.1.2`, `set 1.3.6.1.2.1.1.5.0 jmeno`

Poznámky k typům:

- **Tasmota** sama novou verzi nezná – `F5` ji zjistí z GitHubu (vydání `arendst/Tasmota`) a aktualizace pak
  běží příkazem `Upgrade 1` z `OtaUrl` zařízení. Změna IP adresy zařízení restartuje.
- **MikroTik:** rozhraní, přes které se k routeru připojujete, je označené `◂`; před jeho vypnutím nebo změnou
  adresy aplikace varuje. Změny přes API nejsou v *safe mode*. Kanál aktualizací (stable, long-term, testing,
  development) se mění v `F9 → Kanál aktualizací RouterOS…`; po změně se hned zjistí dostupná verze.
- **WLED:** výstupy = segmenty; firmware se nahrává ve webovém rozhraní (`F5` jen ukáže, že je nová verze).
- **ESPHome:** vyžaduje komponentu `web_server:` v konfiguraci zařízení (čte se z ní stav i ovládání; s `auth:`
  zadejte údaje klávesou `p`). Firmware se kompiluje a nahrává z ESPHome, jméno je v YAML – odsud se nemění.
- **OpenWrt:** přes ubus (`/ubus`, potřebuje `luci` / `rpcd`), uživatel `root`. Rozhraní up/down, hostname, síť
  (statická/DHCP) se aplikuje s automatickým návratem, pokud se spojení ztratí. Upgrade přes LuCI nebo `owut`.
- **UniFi:** lokální účet controlleru (UniFi OS nebo klasický na :8443). Novější konzole (UDR, UDM, UCG…) bez
  přihlášení neprozradí ani verzi Network – poznají se podle `/api/system` a verze se načte po přihlášení.
  `F5` aktualizuje všechna AP a switche, která to nabízejí; v detailu `F2` přejmenuje a `r` restartuje vybrané
  zařízení. Enter na AP ukáže klienty, na switchi nebo bráně porty.
- **Hikvision** (ISAPI, uživatel `admin`): v detailu kanály – u NVR/DVR připojené IP kamery s online stavem,
  u kamery rozlišení a kodek – a disky / SD karta (porucha disku se ukáže i v seznamu). V informacích je odchylka
  hodin zařízení. `F2` přejmenuje zařízení nebo kanál, `n` nastaví síť, `F5` spustí online aktualizaci
  (jen zařízení, která ji podporují a mají internet; jinak firmware nahrajte ve webovém rozhraní).
  Hikvision po několika chybných heslech zamkne přihlášení, proto se odmítnuté údaje znovu neposílají
  a hesla z jiných zařízení se zkusí nejvýš dvakrát.
- **Tiskárna** (SNMP v2c, Printer-MIB; heslo = community, výchozí `public`): stav (připraveno / tiskne / chyby
  jako uvíznutý papír, otevřená dvířka, dochází toner), počet vytištěných stran, náplně s ukazatelem a zásobníky
  papíru. U HP se navíc z webového rozhraní (`/DevMgmt/ProductUsageDyn.xml`) čtou strany barevně / černobíle
  a pro každou náplň počet vytištěných a odhad zbývajících stran. Tiskárna musí mít zapnuté SNMP.
- **SNMP** (v2c): heslo = community (výchozí `public`). Hlavně čtení; rozhraní up/down, popis rozhraní a sysName
  jen se zapisovací community.

## Připojení klienti (`k`)

Seznam klientů připojených k AP / routeru: název, IP, MAC, kde je připojený (AP, Wi-Fi rozhraní, port
switche), SSID, pásmo, signál (zeleně ≥ −65 dBm, žlutě ≥ −75, červeně slabší), rychlost spojení, doba připojení
a přenesená data. Obnovuje se každých 5 s.

- v seznamu zařízení ukáže **všechny klienty**, v detailu jen klienty **vybraného AP / switche** (UniFi) nebo
  **rozhraní** (MikroTik, OpenWrt); na UniFi AP a Wi-Fi rozhraní MikroTiku stačí **Enter** nebo klik (na switchi
  Enter otevře porty, klienty switche ukáže `k`)
- `d` – **odpojit** Wi-Fi klienta (deauth; klient se obvykle hned znovu připojí – třeba k bližšímu AP);
  klienty na kabelu odpojit nejde
- Enter – všechny údaje o klientovi, `o` / klik na záhlaví – řazení (signál, název, IP, připojení, doba),
  `w` – skrýt klienty na kabelu, `r` – obnovit, Esc – zavřít

| Systém | Odkud se klienti berou | Odpojení |
|---|---|---|
| UniFi | `stat/sta` controlleru (Wi-Fi i kabel se switchem a portem) | `cmd/stamgr kick-sta` |
| MikroTik | registrační tabulky `wireless`, `wifi`, `wifiwave2`, CAPsMAN + DHCP leasy a ARP | `registration-table remove` |
| OpenWrt | `iwinfo` (Wi-Fi) + `luci-rpc` (jména, IP, ostatní zařízení) | `hostapd del_client` |

## Porty switche / brány (`P`)

U UniFi v detailu vyberte switch nebo bránu (konzoli) a stiskněte **Enter**, `P` nebo na řádek klikněte.
Pro každý port: linka, rychlost (žlutě 100 M / 10 M a half duplex – typicky vadný kabel), aktuální provoz
(přijímá / odesílá z pohledu portu), přeneseno od startu, příkon PoE, chyby (červeně) a zahozené pakety (šedě)
a **co je na portu připojené** – klienti na kabelu, AP a switche UniFi; port k nadřazenému zařízení nebo do
internetu je označený `↑`. Obnovuje se každých 10 s (controller sám počítá provoz zhruba v tomto intervalu).

- `o` / klik na záhlaví – řazení (číslo portu, provoz, připojení), `d` – skrýt porty bez linky
- Enter – všechny údaje o portu (JSON), `r` – obnovit, Esc – zavřít

## Náhled kamery (`i`)

U kamery Hikvision otevře živý náhled převedený na text. V detailu otevře náhled vybraného kanálu
i **Enter** nebo **kliknutí myší** na řádek kanálu. Snímek se bere
přes ISAPI (`/ISAPI/Streaming/channels/<kanál>01/picture`) a obnovuje se každé 2 s.

| Klávesa | Akce |
|---|---|
| `c` | režim: barevné bloky `▀` (výchozí, dvojnásobné svislé rozlišení) → ASCII art (šedé znaky) → barevné ASCII |
| mezerník | pauza / pokračovat |
| `+` / `-` | rychlejší / pomalejší obnova (0,5–30 s) |
| ← / → | předchozí / další kamera NVR |
| `s` | uložit aktuální snímek jako JPEG do `~/lc-<kamera>-<čas>.jpg` |
| `r` | obnovit hned |
| Esc | zavřít |

Obraz se přizpůsobí velikosti okna (zvětšete terminál nebo zmenšete písmo pro víc detailů).
Převod obrázku dělá knihovna Pillow (`lc.sh` ji po aktualizaci sám doinstaluje).

## Analýza sítě (`a`, F9)

Prověří všechna zařízení v seznamu a vypíše nálezy seřazené podle závažnosti (kritické / varování / info)
s doporučením. Enter přejde na zařízení, `s` uloží zprávu do `~/lc-analyza-<datum>.md`. Nic se nemění.

- **bez hesla:** Shelly bez ochrany, Tasmota bez `WebPassword`, ESPHome `web_server` bez `auth`, MikroTik
  `admin` s prázdným heslem, OpenWrt `root` bez hesla, neaktivovaný Hikvision, WLED (nemá přihlášení, kontroluje
  se OTA zámek)
- **výchozí SNMP community** `public` (čtení) a `private` (zápis)
- **zastaralý firmware** u všech typů, u MikroTiku i RouterBOOT
- **nešifrované a zbytečné služby:** otevřený Telnet / FTP na kterémkoli zařízení; u MikroTiku zapnuté
  telnet / ftp / www / api, správa přístupná z libovolné adresy a zapnutý `/ip proxy` nebo `/ip socks`
  (častý znak napadení)
- **MikroTik – firewall a napadení:** u routeru, který dělá NAT do internetu (masquerade / PPPoE / LTE): žádné
  blokující pravidlo v `input` / `forward`, IPv6 bez firewallu, DNS `allow-remote-requests` bez ochrany vstupu.
  AP a switche bez NAT se za chybějící pravidla nehlásí. U všech: zapnuté UPnP, porty přesměrované z internetu,
  seznam uživatelů a podezřelé skripty / plánovač (stažení a spuštění skriptu, přidávání uživatelů, změna DNS…)
- **neznámá zařízení:** scan sítí (stejné jako u F3) na běžné porty; co není v seznamu, se vypíše s otevřenými
  porty, titulkem webu / Server hlavičkou, SSH bannerem a MAC (z ARP)
- **konflikty adres:** stejná IP s různými MAC v ARP tabulkách (tento počítač, MikroTik, OpenWrt), jiná MAC na
  adrese zařízení ze seznamu, statická IP uvnitř rozsahu DHCP bez pevného přidělení, DHCP přidělil adresu, kterou
  má jiné zařízení staticky
- **více DHCP serverů:** porovnání DHCP serverů na MikroTicích / OpenWrt (typicky AP s ponechaným výchozím DHCP)
  a aktivní `DHCPDISCOVER` z tohoto počítače – ten potřebuje port 68, tedy spuštění s právy root
- **provoz:** offline zařízení, slabý WiFi signál, vysoká teplota, vadný disk a offline kamery (Hikvision),
  ujeté hodiny, odpojená AP / switche (UniFi), UPS na baterii, docházející toner, duplicitní záznamy

Přihlášení s prázdným heslem se zkouší jen tam, kde nehrozí zamčení účtu (ne Hikvision, ne UniFi); v logu
zařízení se ale může objevit neúspěšné přihlášení.

## Konfigurace

`~/.config/lc/config.json`, na Windows `%USERPROFILE%\.config\lc\config.json` (práva 600 – obsahuje hesla):

```json
{
  "devices": [{"host": "192.168.1.50", "type": "shelly"}, {"host": "api://192.168.88.1", "type": "mikrotik"}],
  "credentials": {"<id zařízení nebo adresa>": {"user": "admin", "password": "…"}},
  "defaults": {"mikrotik": {"user": "admin", "password": ""}, "tasmota": {"user": "admin", "password": "…"}},
  "subnets": ["192.168.1.0/24"],
  "refresh_interval": null,
  "layout": "bottom"
}
```

`defaults` = výchozí přihlašovací údaje pro typ zařízení, `refresh_interval` = interval obnovy v sekundách
(`null` = podle typu: Shelly, Tasmota, WLED, ESPHome 5 s, MikroTik a OpenWrt 10 s, UniFi, Hikvision a SNMP 15 s,
tiskárny 30 s).

## Vývoj bez hardwaru

```bash
.venv/bin/python tools/mock_shelly.py &     # 127.0.0.1:8101-8106  (heslo "tajne" na 8105, 8106)
.venv/bin/python tools/mock_tasmota.py &    # 127.0.0.1:8301-8304  (heslo "tajne" na 8302)
.venv/bin/python tools/mock_mikrotik.py &   # http://…:8201, 8202 (REST), api://…:8731, 8732 (heslo "tajne")
.venv/bin/python tools/mock_http_devices.py &  # WLED 8401-8402, ESPHome 8411-8412, OpenWrt 8421, UniFi http://…:8431,
                                               # (AP, switch a brána s porty), Hikvision 8441 (kamera),
                                               # 8442 (NVR) + SADP
.venv/bin/python tools/mock_snmp.py &       # SNMP UDP 1161 (switch, zápis "private"), 1162 (UPS), 1163 (tiskárna)
LC_TASMOTA_LATEST=14.3.0 .venv/bin/lc --no-mdns --no-mndp --config /tmp/lc-mock.json \
    --host 127.0.0.1:8101 --host 127.0.0.1:8301 --host api://127.0.0.1:8731   # atd.
```

Všechna falešná zařízení najednou spustí i `python tools/demo.py` (to dělají `lc.sh --demo` na Linuxu
a `run.bat --demo` na Windows). Na Windows je Python prostředí v `.venv-win\Scripts\python.exe`.

`LC_TASMOTA_LATEST`, `LC_WLED_LATEST`, `LC_ESPHOME_LATEST`, `LC_OPENWRT_LATEST` nahradí dotaz na nejnovější
verzi na internetu (testy, sítě bez internetu).

## Struktura

- `lancommander/app.py`, `app.tcss` – TUI (Textual): seznam, detail, společné akce, hledání
- `lancommander/drivers/base.py` – datový model zařízení a rozhraní ovladače
- `lancommander/drivers/shelly.py`, `tasmota.py`, `wled.py`, `esphome.py`, `mikrotik.py`, `openwrt.py`, `unifi.py`,
  `hikvision.py`, `printer.py`, `snmp.py` – protokol, zobrazení a akce daného typu
- `lancommander/discovery.py` – scan podsítě, mDNS, MNDP, SADP
- `tools/make_screenshots.py` – snímky obrazovky do `docs/` z falešných zařízení
- `lancommander/asciiart.py` – převod snímku kamery na ASCII art / barevný text
- `lancommander/audit.py` – analýza sítě (společné kontroly; kontroly typu v `Driver.audit` / `audit_probe`)
- `lancommander/config.py` – konfigurace a hesla
- `lancommander/widgets.py` – dialogy, prohlížeč, lišta F-kláves

Nový typ zařízení = nový modul v `lancommander/drivers/` (podtřída `Driver`) a záznam v `DRIVERS` v `lancommander/drivers/__init__.py`.
