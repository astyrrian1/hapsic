#!/bin/bash
# The rootless container has a private network namespace. Fail before GitHub
# registration or any writable code if the egress policy cannot be installed.
set -euo pipefail
if [[ $EUID == 0 ]]; then
  nft -f - <<'NFT'
table inet hapsic {
  chain output {
    type filter hook output priority 0; policy drop;
    oifname "lo" accept
    ip daddr 10.0.2.3 udp dport 53 accept
    ip daddr 10.0.2.3 tcp dport 53 accept
    meta nfproto ipv6 reject
    ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/4, 240.0.0.0/4 } reject
    # PlatformIO probes HTTP before using HTTPS. Don't wait for each SYN to time out.
    tcp dport 80 reject with tcp reset
    tcp dport 443 accept
  }
}
NFT
  exec setpriv --reuid=1001 --regid=1001 --clear-groups --no-new-privs \
    --bounding-set=-all --inh-caps=-all --ambient-caps=-all "$0" "$@"
fi
[[ $EUID == 1001 ]]
grep -Eq '^CapBnd:[[:space:]]+0+$' /proc/self/status
grep -Eq '^NoNewPrivs:[[:space:]]+1$' /proc/self/status
umask 077
cd "$HOME/agent"
case "${1:-run}" in
  register)
    [[ ! -e .runner && ! -e .credentials ]]
    name=${2:-halo-hapsic-build}
    [[ $name == halo-hapsic-build || $name == halo-hapsic-build-2 ]]
    IFS= read -r ACTIONS_RUNNER_INPUT_TOKEN
    [[ -n $ACTIONS_RUNNER_INPUT_TOKEN ]]
    export ACTIONS_RUNNER_INPUT_TOKEN
    exec ./config.sh --unattended --url https://github.com/astyrrian1/hapsic \
      --name "$name" --labels hapsic,hapsic-build --work _work
    ;;
  run)
    [[ -s .runner && -s .credentials ]]
    exec ./runsvc.sh
    ;;
  check)
    id
    grep -E '^(CapBnd|NoNewPrivs)' /proc/self/status
    [[ ! -e /dev/kfd && ! -e /dev/dri && ! -e /var/run/docker.sock && -w . && -x ./runsvc.sh ]]
    curl -fsS --max-time 15 https://api.github.com/zen >/dev/null
    python3 - <<'PY'
import socket
for address in ("10.0.2.2", "192.0.2.1", "169.254.169.254", "192.168.0.1", "172.16.0.1"):
    with socket.socket() as probe:
        probe.settimeout(2)
        port = 80 if address == "192.0.2.1" else 443
        assert probe.connect_ex((address, port)) != 0, address
print("Public HTTPS works. No private connections, GPU or container socket.")
PY
    ;;
  *) exit 64 ;;
esac
