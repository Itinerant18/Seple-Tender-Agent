#!/bin/bash
# NAT for the private subnet on a host that also runs Docker.
# Never flush the ruleset: that would wipe Docker's own rules. Only add ours.
set -euo pipefail
source /opt/seple/box.env

sysctl -w net.ipv4.ip_forward=1
IFACE=$(ip -o -4 route show to default | awk '{print $5; exit}')

if ! iptables -t nat -C POSTROUTING -s "$VPC_CIDR" ! -d "$VPC_CIDR" -o "$IFACE" -j MASQUERADE 2>/dev/null; then
  iptables -t nat -A POSTROUTING -s "$VPC_CIDR" ! -d "$VPC_CIDR" -o "$IFACE" -j MASQUERADE
fi

# Docker sets the FORWARD policy to DROP. DOCKER-USER runs first and survives
# docker restarts, so allow VPC traffic (and its replies) there.
iptables -N DOCKER-USER 2>/dev/null || true
if ! iptables -C DOCKER-USER -d "$VPC_CIDR" -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null; then
  iptables -I DOCKER-USER 1 -d "$VPC_CIDR" -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
fi
if ! iptables -C DOCKER-USER -s "$VPC_CIDR" -j ACCEPT 2>/dev/null; then
  iptables -I DOCKER-USER 1 -s "$VPC_CIDR" -j ACCEPT
fi
echo "NAT ready on $IFACE for $VPC_CIDR"
