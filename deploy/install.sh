#!/bin/sh
# Installs the Siri Remote daemon. Run with sudo from the repo root.
set -e
cd "$(dirname "$0")"
getent group uinput >/dev/null || groupadd --system uinput
install -m 644 60-siri-remote-uinput.rules /etc/udev/rules.d/
udevadm control --reload
chgrp uinput /dev/uinput && chmod 660 /dev/uinput
# BlueZ's hog plugin blocks the remote's wake-up write (takes effect on the next bluetooth restart)
install -D -m 644 bluetooth-nohog.conf /etc/systemd/system/bluetooth.service.d/nohog.conf
install -m 644 siri-remote.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now siri-remote
systemctl --no-pager status siri-remote | head -5
