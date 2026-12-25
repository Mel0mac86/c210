#!/usr/bin/env bash
# Installa tutto su Raspberry Pi OS / Debian / Ubuntu a 64 bit. Si può rilanciare.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
die() { printf 'Errore: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || die "lancialo come utente normale, senza sudo (la password viene chiesta quando serve)."
case "$(dpkg --print-architecture)" in
  arm64|amd64) ;;
  *) die "serve un sistema a 64 bit. Reinstalla Raspberry Pi OS (64-bit) con Raspberry Pi Imager." ;;
esac

fetch_and_run() {
  local script; script="$(mktemp)"
  curl -fsSL "$1" -o "$script"
  sudo sh "$script"
  rm -f "$script"
}

command -v curl >/dev/null || { sudo apt-get update; sudo apt-get install -y curl; }
if ! command -v docker >/dev/null; then
  say "Installo Docker"
  fetch_and_run https://get.docker.com
fi
sudo docker compose version >/dev/null 2>&1 || die "manca il plugin 'docker compose'."

if [ ! -f .env ]; then
  say "Preparo la configurazione"
  iface="$(ip -4 route show default | awk '{for(i=1;i<NF;i++) if($i=="dev"){print $(i+1); exit}}')"
  [ -n "$iface" ] || die "nessuna connessione di rete trovata."
  subnet="$(ip -4 route show dev "$iface" scope link | awk '$1 ~ /\// && $1 !~ /^169\.254/ {print $1; exit}')"
  [ -n "$subnet" ] || die "non riesco a riconoscere la rete di casa."
  tz="$(timedatectl show -p Timezone --value 2>/dev/null || true)"
  password="$(od -An -N10 -tx1 /dev/urandom | tr -d ' \n')"

  echo "Le registrazioni consumano le microSD: meglio un SSD già montato, es. /mnt/ssd/frigate"
  read -rp "Cartella delle registrazioni [./media]: " media
  media="${media:-./media}"
  case "$media" in /*|./*) ;; *) die "scrivi un percorso che inizi con / oppure ./" ;; esac
  case "$media" in *[\$\"\'\\]*) die "il percorso contiene caratteri non ammessi." ;; esac

  (umask 077; cat > .env <<EOF
DASHBOARD_PASSWORD=$password
MEDIA_DIR="$media"
LAN_SUBNET=$subnet
TZ=${tz:-Europe/Rome}
EOF
  )
fi

say "Scarico e avvio i programmi (la prima volta può richiedere parecchi minuti)"
sudo docker compose up -d --build

remote=""
read -rp "Attivare l'accesso da fuori casa con Tailscale? [S/n] " answer
if [[ ! "$answer" =~ ^[Nn] ]]; then
  if ! command -v tailscale >/dev/null; then
    say "Installo Tailscale"
    fetch_and_run https://tailscale.com/install.sh
  fi
  say "Collego Tailscale: se compare un link, aprilo e accedi"
  sudo tailscale up
  # Solo i dispositivi del tuo account possono aprirli: nulla è pubblico.
  if sudo tailscale serve --bg --https=443 http://127.0.0.1:8080 &&
     sudo tailscale serve --bg --https=8443 https+insecure://127.0.0.1:8971; then
    remote="$(sudo tailscale serve status | grep -oE 'https://[^ :]+' | head -n1 || true)"
  else
    echo "HTTPS di Tailscale non attivo: abilitalo dal link mostrato e rilancia ./install.sh"
  fi
fi

say "Fatto"
echo "In casa:       http://$(hostname -I | awk '{print $1}'):8080"
[ -z "$remote" ] || echo "Fuori casa:    $remote   (con l'app Tailscale attiva sul telefono)"
echo "Password:      $(sed -n 's/^DASHBOARD_PASSWORD=//p' .env)"
echo "Manca un passo: blocca Internet alle telecamere dal router (vedi README)."
