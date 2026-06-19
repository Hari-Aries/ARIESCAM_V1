#!/bin/bash
case $1 in
  hotspot)
    sudo systemctl stop wpa_supplicant
    sleep 2
    sudo ip addr flush dev wlan0
    sudo ip addr add 192.168.4.1/24 dev wlan0
    sudo systemctl start hostapd dnsmasq
    echo "Hotspot: ARIESCAM_Drone | PW: (see your hostapd.conf)"
    ;;
  client)
    sudo systemctl stop hostapd dnsmasq
    sudo ip addr flush dev wlan0
    sudo systemctl start wpa_supplicant
    echo "IP: $(hostname -I)"
    ;;
esac
