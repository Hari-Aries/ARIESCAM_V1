#!/bin/bash
# Wait for system to fully boot
sleep 10

# Ensure WiFi is free
sudo ip addr flush dev wlan0
sudo ip addr add 192.168.4.1/24 dev wlan0

# Start hotspot services
sudo systemctl restart hostapd
sudo systemctl restart dnsmasq

echo "Hotspot: ARIESCAM_Drone (password in hostapd.conf)"

# Port 80 -> Flask on 5000 so the UI is reachable at plain http://ariescam.drone
# Bookworm uses nftables (not iptables). Own table, recreated each boot = idempotent.
sudo nft delete table ip ariescam 2>/dev/null
sudo nft add table ip ariescam
sudo nft add chain ip ariescam prerouting '{ type nat hook prerouting priority -100 ; }'
sudo nft add rule ip ariescam prerouting iifname "wlan0" tcp dport 80 redirect to :5000
