#!/bin/bash
# Install the M920q IoT VLAN leg (option A): firewall first, then eno2.30.
# Run on the M920q from the repo checkout:
#   sudo host/m920q/iot/apply-iot.sh            # install + verify
#   sudo host/m920q/iot/apply-iot.sh --rollback # remove everything
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
IF=eno2.30
GW=192.168.30.1

ok()   { printf '  \e[32mOK\e[0m   %s\n' "$*"; }
fail() { printf '  \e[31mFAIL\e[0m %s\n' "$*"; exit 1; }
step() { printf '\n== %s\n' "$*"; }

[[ $EUID -eq 0 ]] || fail "run with sudo"
[[ "$(hostname)" == "m920q" ]] || fail "this is $(hostname), not m920q"

if [[ "${1:-}" == "--rollback" ]]; then
    step "Rolling back"
    ifdown "$IF" 2>/dev/null || true
    rm -f /etc/network/interfaces.d/iot
    systemctl disable --now iot-firewall.service 2>/dev/null || true
    for ipt in iptables ip6tables; do
        $ipt -D INPUT -i "$IF" -j IOT-IN 2>/dev/null || true
        $ipt -F IOT-IN 2>/dev/null || true
        $ipt -X IOT-IN 2>/dev/null || true
        $ipt -D DOCKER-USER -i "$IF" -j DROP 2>/dev/null || true
        while $ipt -D DOCKER-USER -i "$IF" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT 2>/dev/null; do :; done
    done
    rm -f /etc/systemd/system/iot-firewall.service /usr/local/sbin/iot-firewall.sh
    systemctl daemon-reload
    ok "IoT leg removed"
    exit 0
fi

step "Preflight"
for f in interfaces-iot iot-firewall.sh iot-firewall.service; do
    [[ -f "$SRC/$f" ]] || fail "missing $SRC/$f (did you git pull?)"
done
ok "source files present"
ip link show eno2 >/dev/null 2>&1 || fail "eno2 not found"
ok "eno2 present"
grep -q 'interfaces.d' /etc/network/interfaces || fail "/etc/network/interfaces does not source interfaces.d/"
ok "interfaces.d is sourced"
if ! dpkg -s vlan >/dev/null 2>&1; then
    apt-get install -y vlan >/dev/null
fi
ok "vlan package installed"

step "Firewall (before the interface exists)"
install -m 755 "$SRC/iot-firewall.sh" /usr/local/sbin/iot-firewall.sh
install -m 644 "$SRC/iot-firewall.service" /etc/systemd/system/iot-firewall.service
systemctl daemon-reload
systemctl enable iot-firewall.service >/dev/null 2>&1
systemctl restart iot-firewall.service
systemctl is-active --quiet iot-firewall.service || fail "iot-firewall.service not active (journalctl -u iot-firewall)"
iptables -C INPUT -i "$IF" -j IOT-IN 2>/dev/null || fail "IPv4 INPUT hook missing"
ip6tables -C INPUT -i "$IF" -j IOT-IN 2>/dev/null || fail "IPv6 INPUT hook missing"
ok "firewall active (IPv4 + IPv6)"
if iptables -C DOCKER-USER -i "$IF" -j DROP 2>/dev/null; then
    ok "Docker ports blocked from $IF"
else
    fail "DOCKER-USER rule missing (is Docker running?)"
fi

step "Interface $IF"
install -m 644 "$SRC/interfaces-iot" /etc/network/interfaces.d/iot
if ip link show "$IF" >/dev/null 2>&1; then
    ifdown "$IF" 2>/dev/null || true
fi
ifup "$IF" || fail "ifup $IF failed"
ip -br addr show "$IF" | grep -q '192.168.30.2/24' || fail "$IF has no 192.168.30.2/24"
ok "$IF up: $(ip -br addr show "$IF" | awk '{$1=$2=""; print $0}' | xargs)"
[[ "$(sysctl -n net.ipv6.conf.eno2/30.accept_ra)" == "0" ]] || fail "accept_ra is not 0 on $IF"
ok "IPv6 router advertisements ignored on $IF"
ip route show default | grep -q 'dev eno2 ' || fail "default route is not via eno2!"
ip route show default | grep -q "dev $IF" && fail "default route leaked onto $IF!"
ok "default route still via eno2"
ping -c1 -W1 "$GW" >/dev/null 2>&1 || true   # ICMP is firewalled (IoT->Gateway); this just triggers ARP
sleep 1
if ip neigh show dev "$IF" "$GW" | grep -q lladdr; then
    ok "gateway $GW answers ARP (VLAN 30 tagging OK)"
else
    printf '  \e[33mWARN\e[0m gateway %s not answering ARP: check VLAN 30 tagging on the Flex Mini port + uplink\n' "$GW"
fi

step "Done"
cat <<EOF
Now test from a phone ON THE IoT SSID. All of these must FAIL to load:
  http://192.168.30.2:8123     (Home Assistant)
  https://192.168.30.2         (nginx)
  https://192.168.30.2:10443   (Scrypted / Docker port)
Rollback any time:  sudo $0 --rollback
EOF
