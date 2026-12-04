#! /bin/bash
set -e

# Avoid xapi-project/xen-api#5799: wait for the bridge MAC to be fixed,
# i.e. to be the MAC of the physical NIC (eth0, ens4...)
br_mac=$(cat /sys/class/net/xenbr0/address)
grep -qxF "$br_mac" /sys/class/net/*/device/net/*/address

ping -c1 "$1"
