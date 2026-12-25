# Telecamere Tapo C210 senza cloud

Un Raspberry Pi registra le telecamere in casa e offre una dashboard per vederle e
comandarle anche da fuori, senza passare dai server TP-Link.

```
C210 ──(solo rete di casa)──> Raspberry: Frigate + dashboard ──(Tailscale)──> telefono
  └──X Internet bloccato dal router
```

## Cosa fa

- Cerca le telecamere in rete, verifica la password e configura Frigate da sola
- Diretta con audio, movimento, posizioni salvate, foto
- Privacy, sirena, allarme, rilevamento, inseguimento, visione notturna, LED, riavvio
- Attiva o disattiva una telecamera o tutte insieme; per ognuna scegli foto, video o entrambi
- Eventi (persone, auto, cani, gatti) con foto e video da vedere o scaricare
- Spazio su disco e giorni di conservazione

## Cosa comprare

| Pezzo | Consiglio |
|---|---|
| Scheda | **Raspberry Pi 5, 8 GB** (4 GB bastano per 1–2 telecamere) |
| Alimentatore | Quello ufficiale da 27 W |
| Raffreddamento | Active Cooler o case con ventola |
| Disco | SSD da 500 GB o più, USB 3 o NVMe con HAT |
| microSD | 32 GB, solo per il sistema operativo |
| Rete | Cavo Ethernet verso il router |

Con 4 o più telecamere conviene aggiungere un acceleratore Hailo-8L (AI HAT+ da 13 TOPS),
da configurare a mano seguendo la
[guida di Frigate](https://docs.frigate.video/frigate/installation#hailo-8).

Se vuoi il riconoscimento dei volti, scegli un **mini PC Intel N100** con 8 GB o più al posto del
Raspberry: `install.sh` funziona allo stesso modo su Debian o Ubuntu.

## Installazione

### 1. Telecamere, dall'app Tapo

1. Aggiorna il firmware.
2. *Impostazioni → Impostazioni avanzate → Account telecamera*: crea utente e password.
3. Se c'è, attiva *Compatibilità con terze parti* (di solito in Tapo Lab o Servizi di terze parti).
4. Nel router assegna un IP fisso a ogni telecamera.

### 2. Raspberry

Installa **Raspberry Pi OS (64-bit)** con Raspberry Pi Imager, collega e monta l'SSD, poi:

```bash
sudo apt install -y git
git clone https://github.com/Mel0mac86/c210.git
cd c210
./install.sh
```

Alla fine compaiono gli indirizzi e la password. Installa **Tailscale** sul telefono con lo
stesso account, apri l'indirizzo «Fuori casa» e aggiungilo alla schermata Home.

### 3. Aggiungi le telecamere

Premi **Aggiungi telecamera**. Per i comandi, con i firmware recenti, serve anche la
password dell'account TP-Link: viene usata solo in locale.

### 4. Blocca Internet alle telecamere

È il passo che esclude davvero il cloud e **va fatto sul router**: la dashboard non può farlo.
Nega Internet agli IP delle telecamere (parental control, filtri o VLAN), anche in IPv6.
Se puoi, lascia aperta solo la porta UDP 123 per l'orologio.

Verifica: con il telefono in 4G e **Tailscale spento**, l'app Tapo deve dare la telecamera offline.

## Attivare e disattivare

- **Attiva:** scopre l'obiettivo e salva quando vede una persona, un'auto, un cane o un gatto.
- **Disattivata:** non salva nulla e copre l'obiettivo. Per coprirlo servono i comandi Tapo:
  se la telecamera non risponde, la dashboard avvisa.
- **Solo foto:** ferma anche la registrazione continua di quella telecamera.
- **Registra 30 secondi**, nella diretta, salva subito un video tra gli eventi.
- Coprire l'obiettivo con «Privacy» disattiva la telecamera; per riaccenderla usa «Attiva».

Queste scelte valgono anche dopo un riavvio e hanno la precedenza su quelle fatte in Frigate.

## Riconoscimento dei volti

Persone, auto, cani e gatti vengono riconosciuti sempre. Per sapere anche **chi** è una
persona, vai in *Sistema*, attiva **Riconoscimento dei volti**, salva e aggiungi le foto.

| Dispositivo | Volti |
|---|---|
| Mini PC Intel/AMD con AVX2 (es. Intel N100) | Supportato, già attivo |
| Raspberry Pi 5 | Sperimentale, si attiva a mano: la guida di Frigate chiede AVX2, che i Raspberry non hanno |
| Intel/AMD senza AVX2 | Non disponibile |

- Al primo avvio scarica i modelli da GitHub; poi tutto resta in locale.
- L'analisi usa il video 640×360: riconosce solo volti vicini e ben illuminati.
- Non usarlo per aprire porte o disattivare allarmi: può sbagliare.
- Inquadra solo la tua proprietà e avvisa chi entra: sono dati biometrici.

## Uso quotidiano

- **Aggiornare:** `git pull && sudo docker compose up -d --build`
- **Password dimenticata:** è in `.env`; se la cambi, rilancia `sudo docker compose up -d`
- **Notifiche:** si attivano in *Sistema → Apri Frigate completo → Impostazioni → Notifiche*,
  usando l'indirizzo Tailscale. La prima password di Frigate (utente `admin`) è in
  `sudo docker compose logs frigate | grep -i password`
- **Zone e maschere** create in Frigate restano quando la dashboard aggiorna la configurazione

## Sicurezza

- Non aprire porte sul router: l'accesso esterno passa solo da Tailscale.
- In casa la dashboard usa `http`; con l'indirizzo Tailscale è `https` ovunque.
- `.env` e `data/` contengono password: restano sul Raspberry e sono esclusi da Git.

## Sviluppo

```bash
cd dashboard && pip install -r requirements.txt pytest && python -m pytest
```
