#!/bin/bash
# upstop.sh <ip>: stop Ubuntu's own upgrade run where it is running (it ends between packages), so apt is free for the install.
echo "$1 $(tailscale ssh ubuntu@$1 's=$(systemctl is-active apt-daily-upgrade.service); [ "$s" = activating ] && sudo systemctl stop --no-block apt-daily-upgrade.service; echo $s java=$(command -v java) cmake=$(command -v cmake)' 2>&1 | tail -1)"
