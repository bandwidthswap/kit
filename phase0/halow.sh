#!/bin/sh
# The HaLow data plane on the bench (radio/PLAN.md, Section 7; step 8 of the radio plan), run from the Mac over SSH:
# a WireGuard tunnel over the HaLow link's two fixed addresses, a second payer process on the house's node that buys from
# the cabin's hop across it, and the hourly purchase that puts bytes on the radio. Each step is idempotent and ends with
# its check. Nothing here edits the house's first link: /etc/bwkit/config.json, /var/lib/bwkit and their units stay as
# they are.
#
#   phase0/halow.sh tunnel     wg1 on both nodes over the HaLow addresses (the house 10.79.0.1, the cabin 10.79.0.2);
#                              installs wireguard-tools on the cabin if it has none
#   phase0/halow.sh file       the cabin: one file of FILE_MB megabytes of random bytes, served on the tunnel address only
#   phase0/halow.sh measure    RUNS unpaid transfers of that file, reading wg1's byte counters at both ends around each:
#                              the path's normal loss, from which the link's margin is set (paper, Appendix A.1)
#   phase0/halow.sh cabin      the cabin's hop: meter wg1, the link's terms (LINK_MARGIN is required: the figure the owner
#                              agreed after `measure`), a baseline, the announcement registered with the Mint
#   phase0/halow.sh house      the house: the second payer process "LINK" (its directory with the payer's own key and peer
#                              list, its configuration, a baseline), the hourly receipt on its own timer, and the hourly
#                              purchase at FETCH_MINUTE past
#   phase0/halow.sh check      what is there, nothing changed
#   phase0/halow.sh undo       the house's second timers off, wg1 down on both, the cabin's configuration back from the
#                              copy `cabin` kept; the second process's directory and its records are left where they are
#
# Order: tunnel, file, measure, then the owner's word on the margin, cabin, house. Put a step onto a node after the hour's
# receipt has settled and its lock is held, and not while a purchase runs (twenty past for the neighbor's, FETCH_MINUTE
# past for this one).
#
# From the tailnet: SSH_SUFFIX=-ts reaches both nodes by the -ts aliases in ~/.ssh/config. SSH to the house by its tailnet
# address is counted by the first link's meter (tailscale0); these steps send a few kilobytes that way and no file.
#
# Nothing here prints or copies a private key off a node. WireGuard's keys are made on each node and only the public
# halves cross; the second payer process gets the payer's own key by a copy on the node itself.
set -eu
kit="$(cd "$(dirname "$0")/.." && pwd)"
SSH="ssh -o ConnectTimeout=8 -o BatchMode=yes"
SSH_SUFFIX="${SSH_SUFFIX:-}"
HOUSE="${HOUSE:-bw-house}"
CABIN="${CABIN:-bw-cabin}"
LINK="${LINK:-cabin}"                           # the second process's name: /var/lib/bwkit-$LINK, /etc/bwkit/$LINK.json
HALOW_HOUSE="${HALOW_HOUSE:-10.78.0.2}"         # the HaLow ports' fixed addresses (the `halow` profile on each Pi)
HALOW_CABIN="${HALOW_CABIN:-10.78.0.1}"
WG_IF="${WG_IF:-wg1}"                           # wg0 on the house is the bench tunnel to bw-forest
WG_HOUSE="${WG_HOUSE:-10.79.0.1}"
WG_CABIN="${WG_CABIN:-10.79.0.2}"
WG_PORT="${WG_PORT:-51821}"
FILE_MB="${FILE_MB:-20}"
FILE_PORT="${FILE_PORT:-8711}"
FETCH_MINUTE="${FETCH_MINUTE:-40}"
RUNS="${RUNS:-10}"
HOUSE_RADIO_IF="${HOUSE_RADIO_IF:-eth1}"        # the house's radio port, read beside the tunnel's counters by the purchase

say() { printf '\n== %s\n' "$*"; }
run() { h="$1"; shift; $SSH "$h$SSH_SUFFIX" "$@"; }
shq() { printf "'%s'" "$(printf %s "$1" | sed "s/'/'\\\\''/g")"; }
sudo_sh() { h="$1"; shift; a=""; for x in "$@"; do a="$a $(shq "$x")"; done; $SSH "$h$SSH_SUFFIX" "sudo sh -s --$a"; }   # script on stdin; the rest as $1..

step_tunnel() {
  say "tunnel: WireGuard $WG_IF between $HOUSE ($WG_HOUSE) and $CABIN ($WG_CABIN), over the HaLow addresses $HALOW_HOUSE and $HALOW_CABIN"
  for h in "$HOUSE" "$CABIN"; do
    sudo_sh "$h" "$WG_IF" <<'EOS'
set -e
wgif="$1"
command -v wg >/dev/null 2>&1 || DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y -q wireguard-tools >/dev/null
install -d -m 0700 /etc/wireguard
if [ ! -s "/etc/wireguard/$wgif.key" ]; then (umask 077; wg genkey > "/etc/wireguard/$wgif.key"); fi
wg pubkey < "/etc/wireguard/$wgif.key" > "/etc/wireguard/$wgif.pub"
echo "$(hostname): key present, public $(cat "/etc/wireguard/$wgif.pub")"
EOS
  done
  house_pub="$(run "$HOUSE" "sudo cat /etc/wireguard/$WG_IF.pub")"
  cabin_pub="$(run "$CABIN" "sudo cat /etc/wireguard/$WG_IF.pub")"
  for pair in "$HOUSE $WG_HOUSE $cabin_pub $WG_CABIN $HALOW_CABIN" "$CABIN $WG_CABIN $house_pub $WG_HOUSE $HALOW_HOUSE"; do
    set -- $pair
    sudo_sh "$1" "$WG_IF" "$2" "$3" "$4" "$5" "$WG_PORT" <<'EOS'
set -e
umask 077
wgif="$1"; addr="$2"; peer_pub="$3"; peer_addr="$4"; peer_halow="$5"; port="$6"
cat > "/etc/wireguard/$wgif.conf" <<EOC
# Bandwidth Swap: the tunnel over the HaLow link (radio/PLAN.md, Section 7). Both ends meter this interface, so they
# count the same packets. The private key stays in /etc/wireguard/$wgif.key.
[Interface]
Address = $addr/30
ListenPort = $port
PostUp = wg set %i private-key /etc/wireguard/$wgif.key

[Peer]
PublicKey = $peer_pub
AllowedIPs = $peer_addr/32
Endpoint = $peer_halow:$port
PersistentKeepalive = 25
EOC
systemctl enable -q "wg-quick@$wgif"
systemctl restart "wg-quick@$wgif"
echo "$(hostname): $wgif $addr, peer $peer_addr at $peer_halow:$port"
EOS
  done
  sleep 3
  check_tunnel
}

check_tunnel() {
  say "tunnel check"
  for h in "$HOUSE" "$CABIN"; do printf '%s: ' "$h"; run "$h" "sudo wg show $WG_IF | grep -E 'latest handshake|transfer' | tr -s ' ' | tr '\n' ';'"; echo; done
  run "$HOUSE" "ping -c 30 -i 0.3 -q $WG_CABIN | tail -2"
}

step_file() {
  say "the cabin's file: $FILE_MB MB of random bytes, served at http://$WG_CABIN:$FILE_PORT/ on the tunnel address only"
  sudo_sh "$CABIN" "$FILE_MB" "$WG_CABIN" "$FILE_PORT" "$WG_IF" <<'EOS'
set -e
mb="$1"; addr="$2"; port="$3"; wgif="$4"
install -d -m 0755 /srv/bwkit-halow
f="/srv/bwkit-halow/${mb}MB.bin"
if [ ! -f "$f" ] || [ "$(stat -c %s "$f")" != "$((mb * 1048576))" ]; then
  head -c "$((mb * 1048576))" /dev/urandom > "$f.new" && mv "$f.new" "$f"
fi
chmod 0644 "$f"
cat > /etc/systemd/system/bwkit-halow-file.service <<EOC
[Unit]
Description=Bandwidth Swap: the file the house buys across the HaLow link, on the tunnel address only
After=wg-quick@$wgif.service
Wants=wg-quick@$wgif.service

[Service]
DynamicUser=yes
ExecStart=/usr/bin/python3 -m http.server $port --bind $addr --directory /srv/bwkit-halow
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOC
systemctl daemon-reload
systemctl enable -q bwkit-halow-file
systemctl restart bwkit-halow-file
sleep 2
echo "$(hostname): bwkit-halow-file $(systemctl is-active bwkit-halow-file), $(stat -c %s "$f") bytes at $f"
EOS
  run "$HOUSE" "curl -s -o /dev/null -r 0-1023 --max-time 20 -w 'the house reads it through the tunnel: http %{http_code}, %{size_download} bytes\n' http://$WG_CABIN:$FILE_PORT/${FILE_MB}MB.bin"
}

counters() { run "$1" "cat /sys/class/net/$WG_IF/statistics/rx_bytes /sys/class/net/$WG_IF/statistics/tx_bytes | tr '\n' ' '"; }

step_measure() {
  say "$RUNS unpaid transfers of $FILE_MB MB through $WG_IF, each end's count of the same transfer (rx + tx on $WG_IF)"
  echo "run  seconds  house_bytes  cabin_bytes  gap_bytes  gap_of_larger"
  i=1
  while [ "$i" -le "$RUNS" ]; do
    set -- $(counters "$HOUSE"); h0=$(( $1 + $2 ))
    set -- $(counters "$CABIN"); c0=$(( $1 + $2 ))
    out="$(run "$HOUSE" "curl -s -o /dev/null --max-time 1200 -w '%{http_code} %{size_download} %{time_total}' http://$WG_CABIN:$FILE_PORT/${FILE_MB}MB.bin")" || out="000 0 0"
    sleep 2
    set -- $(counters "$HOUSE"); h1=$(( $1 + $2 ))
    set -- $(counters "$CABIN"); c1=$(( $1 + $2 ))
    set -- $out; code="$1"; size="$2"; secs="$3"
    hb=$(( h1 - h0 )); cb=$(( c1 - c0 ))
    awk -v i="$i" -v s="$secs" -v h="$hb" -v c="$cb" -v code="$code" -v size="$size" 'BEGIN {
      g = h - c; if (g < 0) g = -g; m = (h > c) ? h : c;
      printf "%-4d %-8.1f %-12d %-12d %-10d %.4f%s\n", i, s, h, c, g, (m > 0) ? g / m : 0, (code == 200) ? "" : "   (http " code ", " size " bytes: not a whole transfer)" }'
    i=$(( i + 1 ))
  done
  echo "The margin is a fraction of the larger count (spec, Section 8). Bring the owner the figures before \`cabin\` announces one."
}

step_cabin() {
  [ -n "${LINK_MARGIN:-}" ] || { echo "LINK_MARGIN is required: the margin the owner agreed after \`measure\` (e.g. LINK_MARGIN=0.03)" >&2; exit 2; }
  price="${LINK_PRICE:-0.10}"; minb="${LINK_MIN_BYTES:-65536}"; patience="${LINK_PATIENCE:-0}"
  medium="${LINK_MEDIUM:-halow}"; range="${LINK_RANGE:-building}"; tol="${LINK_CLOCK_TOL:-15}"
  say "the cabin's hop: meter $WG_IF; the link $price USD/GB, margin $LINK_MARGIN, min_bytes $minb, patience $patience, $medium/$range, clock tolerance $tol s, prepay yes (no lock required)"
  house_nym="$(run "$HOUSE" 'sudo -u bwkit bwkit nym')"
  sudo_sh "$CABIN" "$WG_IF" "$price" "$LINK_MARGIN" "$minb" "$patience" "$medium" "$range" "$tol" <<'EOS'
set -e
cp -n /etc/bwkit/config.json /etc/bwkit/config.json.pre-halow
python3 - "$@" <<'PYC'
import json, sys
p = '/etc/bwkit/config.json'
c = json.load(open(p))
c['iface'] = sys.argv[1]
c['link'] = {'price': float(sys.argv[2]), 'margin': float(sys.argv[3]), 'min_bytes': int(sys.argv[4]), 'patience_windows': int(sys.argv[5]),
             'medium': sys.argv[6], 'range_class': sys.argv[7], 'clock_tolerance_s': int(sys.argv[8]), 'prepay': True}
c['prepay'] = {'require_lock': False}
json.dump(c, open(p, 'w'), indent=2)
print('hop config: iface', c['iface'], 'link', c['link'], 'prepay', c['prepay'])
PYC
EOS
  run "$CABIN" "sudo -u bwkit bwkit peer add $HOUSE '$house_nym' >/dev/null; sudo systemctl restart bwkit; sleep 1; echo \"\$(hostname): bwkit \$(systemctl is-active bwkit)\"; sudo -u bwkit bwkit sample"
  run "$CABIN" 'sudo -u bwkit bwkit announce'
  say "the cabin's status"
  run "$CABIN" 'curl -s http://127.0.0.1:8710/status | head -c 600; echo'
}

step_house() {
  say "the house's second payer process \"$LINK\": /var/lib/bwkit-$LINK, /etc/bwkit/$LINK.json, bwkit-receipt@$LINK.timer, and the purchase at $FETCH_MINUTE past"
  cabin_nym="$(run "$CABIN" 'sudo -u bwkit bwkit nym')"
  COPYFILE_DISABLE=1 tar --no-xattrs -C "$kit" -cf - 'systemd/bwkit-receipt@.service' 'systemd/bwkit-receipt@.timer' | run "$HOUSE" 'mkdir -p ~/kit && tar -C ~/kit -xf - && sudo install -m 0644 ~/kit/systemd/bwkit-receipt@.service ~/kit/systemd/bwkit-receipt@.timer /etc/systemd/system/'
  sudo_sh "$HOUSE" "$LINK" "$WG_IF" "$CABIN" "$WG_CABIN" "$FILE_PORT" "$FILE_MB" "$FETCH_MINUTE" "$cabin_nym" "$HOUSE_RADIO_IF" <<'EOS'
set -e
link="$1"; wgif="$2"; cabin="$3"; cabin_addr="$4"; port="$5"; mb="$6"; minute="$7"; cabin_nym="$8"; radio_if="$9"
dir="/var/lib/bwkit-$link"; cfg="/etc/bwkit/$link.json"
install -d -o bwkit -g bwkit -m 0750 "$dir"
# the payer's own key and peer list, copied on the node: the second process is the same payer (radio/PLAN.md, 7.4, choice 1)
[ -f "$dir/key.priv" ] || install -o bwkit -g bwkit -m 0600 /var/lib/bwkit/key.priv "$dir/key.priv"
[ -f "$dir/peers.json" ] || install -o bwkit -g bwkit -m 0644 /var/lib/bwkit/peers.json "$dir/peers.json"
python3 - "$cfg" "$wgif" "$cabin" "$cabin_addr" <<'PYC'
import json, sys
cfg, wgif, cabin, addr = sys.argv[1:5]
first = json.load(open('/etc/bwkit/config.json'))
c = {'role': 'payer', 'name': first['name'], 'iface': wgif, 'hop_name': cabin, 'hop_url': 'http://%s:8710' % addr,
     'mint': first['mint'], 'prepay': {'enabled': True}}
json.dump(c, open(cfg, 'w'), indent=2)
print('second payer config:', c)
PYC
chmod 0644 "$cfg"
as_link() { sudo -u bwkit env BWKIT_DIR="$dir" BWKIT_CONFIG="$cfg" bwkit "$@"; }
as_link peer add "$cabin" "$cabin_nym" >/dev/null
[ "$(as_link nym)" = "$(sudo -u bwkit bwkit nym)" ] || { echo "the second process is not the same payer: stopping" >&2; exit 1; }
as_link sample

cat > /usr/local/bin/bwkit-fetch-halow <<'EOC'
#!/bin/sh
# The house's hourly purchase from the cabin: one file fetched through the tunnel over the HaLow link, so real bytes
# cross the metered interface on both ends (radio/PLAN.md, Section 7). Around it the byte counters of the tunnel and of
# the radio port are read, so the purchase line shows the rate and how many bytes on the radio port each metered byte
# cost (the tunnel's headers and the link's retransmissions, which are the hop's cost: paper, Section 3.6); the same
# goes as one JSON line to purchases.jsonl in the second process's directory.
url="$1"; metered="$2"; radio="$3"; record="$4/purchases.jsonl"
counters() { cat "/sys/class/net/$metered/statistics/rx_bytes" "/sys/class/net/$metered/statistics/tx_bytes" "/sys/class/net/$radio/statistics/rx_bytes" "/sys/class/net/$radio/statistics/tx_bytes" 2>/dev/null | tr '\n' ' '; }
before="$(counters)"; t0="$(date +%s)"
out="$(curl -s -o /dev/null --max-time 1500 -w '%{http_code} %{size_download} %{time_total}' "$url")"; rc=$?
after="$(counters)"
set -- $out; code="${1:-?}"; bytes="${2:-0}"; secs="${3:-0}"
set -- $before; m_rx0="${1:-0}"; m_tx0="${2:-0}"; r_rx0="${3:-0}"; r_tx0="${4:-0}"
set -- $after; m_rx=$(( ${1:-0} - m_rx0 )); m_tx=$(( ${2:-0} - m_tx0 )); r_rx=$(( ${3:-0} - r_rx0 )); r_tx=$(( ${4:-0} - r_tx0 ))
if [ "$rc" = 0 ] && [ "$code" = 200 ] && [ "$bytes" -gt 1000000 ]; then
  rate="$(awk -v b="$bytes" -v s="$secs" 'BEGIN { printf "%.2f", (s > 0) ? b * 8 / s / 1e6 : 0 }')"
  ratio="$(awk -v a="$r_rx" -v b="$m_rx" 'BEGIN { printf "%.3f", (b > 0) ? a / b : 0 }')"
  logger -t bwkit-fetch-halow "purchase: $bytes bytes in $secs s, $rate Mbit/s, from $url; $metered rx +$m_rx tx +$m_tx, $radio rx +$r_rx tx +$r_tx, radio/metered $ratio"
  [ -f "$record" ] || install -o bwkit -g bwkit -m 0644 /dev/null "$record"
  printf '{"t":%s,"bytes":%s,"seconds":%s,"mbit_s":%s,"source":"%s","%s":{"rx":%s,"tx":%s},"%s":{"rx":%s,"tx":%s},"radio_per_metered":%s}\n' \
    "$t0" "$bytes" "$secs" "$rate" "$url" "$metered" "$m_rx" "$m_tx" "$radio" "$r_rx" "$r_tx" "$ratio" >> "$record"
  exit 0
fi
logger -t bwkit-fetch-halow "purchase failed: $url (curl $rc, http $code, $bytes bytes)"
exit 1
EOC
chmod 755 /usr/local/bin/bwkit-fetch-halow
cat > /etc/systemd/system/bwkit-fetch-halow.service <<EOC
[Unit]
Description=Bandwidth Swap: the house's hourly purchase from the cabin, across the HaLow link
After=wg-quick@$wgif.service
[Service]
Type=oneshot
ExecStart=/usr/local/bin/bwkit-fetch-halow http://$cabin_addr:$port/${mb}MB.bin $wgif $radio_if $dir
EOC
cat > /etc/systemd/system/bwkit-fetch-halow.timer <<EOC
[Unit]
Description=Bandwidth Swap: buy from the cabin every hour, $minute minutes past
[Timer]
OnCalendar=*-*-* *:$minute:00
Persistent=false
[Install]
WantedBy=timers.target
EOC
systemctl daemon-reload
systemctl enable -q --now "bwkit-receipt@$link.timer" bwkit-fetch-halow.timer
systemctl list-timers --no-pager "bwkit-receipt@$link.timer" bwkit-fetch-halow.timer bwkit-receipt.timer bwkit-fetch.timer | head -6
echo "what the second process would lock for the window open now:"
as_link lock --print | tail -3
EOS
}

step_check() {
  say "the tunnel"
  for h in "$HOUSE" "$CABIN"; do printf '%s: ' "$h"; run "$h" "sudo wg show $WG_IF 2>/dev/null | grep -E 'latest handshake|transfer' | tr -s ' ' | tr '\n' ';'; systemctl is-enabled wg-quick@$WG_IF 2>/dev/null || true"; done
  run "$HOUSE" "ping -c 5 -i 0.3 -q $WG_CABIN 2>&1 | tail -2" || true
  say "the cabin"
  run "$CABIN" "python3 -c \"import json; c=json.load(open('/etc/bwkit/config.json')); print('iface', c.get('iface'), 'link', c.get('link'), 'prepay', c.get('prepay'))\"; echo \"bwkit \$(systemctl is-active bwkit), file server \$(systemctl is-active bwkit-halow-file 2>/dev/null)\"; ls /etc/bwkit/config.json.pre-halow 2>/dev/null || echo 'no config.json.pre-halow'"
  say "the house's second process"
  run "$HOUSE" "cat /etc/bwkit/$LINK.json 2>/dev/null || echo 'no /etc/bwkit/$LINK.json'; systemctl list-timers --all --no-pager 'bwkit-receipt@$LINK.timer' bwkit-fetch-halow.timer 2>/dev/null | head -4; journalctl -u 'bwkit-receipt@$LINK' -n 4 --no-pager -o short-iso 2>/dev/null | cut -c1-240; journalctl -t bwkit-fetch-halow -n 3 --no-pager -o short-iso 2>/dev/null | cut -c1-240"
  say "the first link, untouched"
  run "$HOUSE" "python3 -c \"import json; c=json.load(open('/etc/bwkit/config.json')); print('iface', c['iface'], 'hop', c['hop_name'], 'prepay', c.get('prepay'))\"; systemctl list-timers --no-pager bwkit-receipt.timer bwkit-fetch.timer | head -3"
}

step_undo() {
  say "undo: the house's second timers off, $WG_IF down on both, the cabin's configuration back"
  run "$HOUSE" "sudo systemctl disable -q --now 'bwkit-receipt@$LINK.timer' bwkit-fetch-halow.timer 2>/dev/null; sudo systemctl disable -q --now wg-quick@$WG_IF 2>/dev/null; echo \"\$(hostname): second timers off, $WG_IF down; /var/lib/bwkit-$LINK and /etc/bwkit/$LINK.json are left\"" || true
  run "$CABIN" "sudo systemctl disable -q --now bwkit-halow-file 2>/dev/null; sudo systemctl disable -q --now wg-quick@$WG_IF 2>/dev/null; if [ -f /etc/bwkit/config.json.pre-halow ]; then sudo cp /etc/bwkit/config.json.pre-halow /etc/bwkit/config.json && sudo systemctl restart bwkit && sudo -u bwkit bwkit sample >/dev/null && echo \"\$(hostname): configuration back from config.json.pre-halow, bwkit \$(systemctl is-active bwkit)\"; else echo \"\$(hostname): no config.json.pre-halow: the configuration was not changed by this script\"; fi" || true
  echo "The cabin's announcement stays in the Mint's registry: an announcement is never withdrawn, and with no receipt it governs nothing."
}

case "${1:-}" in
  tunnel) step_tunnel ;;
  file) step_file ;;
  measure) step_measure ;;
  cabin) step_cabin ;;
  house) step_house ;;
  check) step_check ;;
  undo) step_undo ;;
  *) sed -n '2,30p' "$0"; exit 2 ;;
esac
