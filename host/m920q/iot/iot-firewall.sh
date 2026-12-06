#!/bin/sh
# Host firewall for the M920q's IoT VLAN leg (eno2.30).
# IoT devices share L2 with this interface, so UniFi's zone firewall does not
# sit between them and the M920q. Only Matter + mDNS are allowed in; every
# other service on the box (SSH, HA web, nginx, AdGuard, Docker ports) is
# unreachable from VLAN 30. Idempotent: safe to rerun.
set -eu
IF=eno2.30

for ipt in iptables ip6tables; do
    # dedicated chain, rebuilt on every run
    $ipt -N IOT-IN 2>/dev/null || $ipt -F IOT-IN
    $ipt -C INPUT -i "$IF" -j IOT-IN 2>/dev/null || $ipt -I INPUT 1 -i "$IF" -j IOT-IN

    $ipt -A IOT-IN -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
    $ipt -A IOT-IN -m conntrack --ctstate INVALID -j DROP
    $ipt -A IOT-IN -p udp --dport 5353 -j ACCEPT   # mDNS (Matter discovery)
    $ipt -A IOT-IN -p udp --sport 5540 -j ACCEPT   # Matter devices -> controller (subscription reports)
done

ip6tables -A IOT-IN -p ipv6-icmp -j ACCEPT          # neighbor discovery; IPv6 breaks without it

iptables  -A IOT-IN -p udp --dport 4002 -j ACCEPT   # Govee LAN API replies (bulbs -> HA)
iptables  -A IOT-IN -j DROP
ip6tables -A IOT-IN -j DROP

# Docker-published ports are DNAT'd through FORWARD and skip INPUT; block them too.
for ipt in iptables ip6tables; do
    if $ipt -nL DOCKER-USER >/dev/null 2>&1; then
        $ipt -C DOCKER-USER -i "$IF" -j DROP 2>/dev/null || $ipt -I DOCKER-USER 1 -i "$IF" -j DROP
        # replies to container-initiated connections (Scrypted -> cameras); keep above the DROP
        while $ipt -D DOCKER-USER -i "$IF" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT 2>/dev/null; do :; done
        $ipt -I DOCKER-USER 1 -i "$IF" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
    fi
done

echo "iot-firewall: rules applied on $IF"
