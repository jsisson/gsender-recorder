#!/usr/bin/env bash
# Sets up a minimal Klipper on this Pi that only reads a USB accelerometer
# (Mellow FLY, BTT or Fysetc ADXL345 USB), so the gSender recorder can save
# its samples with each job. Nothing here touches gSender or the CNC.
#
# Run from the folder containing gsender_recorder.py, as your normal user:
#   bash install-accel.sh
# Run it again any time to update Klipper; your ~/cnc-accel.cfg is kept.
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
  echo "Run this as your normal user (it uses sudo where needed)."; exit 1
fi
HERE="$(cd "$(dirname "$0")" && pwd)"
KLIPPER_DIR="$HOME/klipper"
VENV="$HOME/klippy-env"
CFG="$HOME/cnc-accel.cfg"
SOCKET=/tmp/klippy_uds
ENV_FILE=/etc/gsender-recorder.env

echo "Installing packages..."
sudo apt-get update -qq
sudo apt-get install -y git python3-venv python3-dev libffi-dev build-essential

if [ -d "$KLIPPER_DIR/.git" ]; then
  echo "Updating Klipper in $KLIPPER_DIR..."
  git -C "$KLIPPER_DIR" pull --ff-only
else
  echo "Downloading Klipper to $KLIPPER_DIR..."
  git clone --depth 1 https://github.com/Klipper3d/klipper.git "$KLIPPER_DIR"
fi

echo "Setting up Klipper's Python environment in $VENV..."
[ -d "$VENV" ] || python3 -m venv "$VENV"
"$VENV/bin/pip" install -q -r "$KLIPPER_DIR/scripts/klippy-requirements.txt"

# Klipper reads the board over USB serial.
sudo usermod -aG dialout "$USER"

if [ -f "$CFG" ]; then
  echo "Keeping your existing $CFG"
else
  mapfile -t BOARDS < <(ls /dev/serial/by-id/ 2>/dev/null | grep -i '^usb-Klipper_' || true)
  if [ "${#BOARDS[@]}" -eq 0 ]; then
    echo "No Klipper USB board found in /dev/serial/by-id/. Plug in the"
    echo "accelerometer and run this again."; exit 1
  fi
  if [ "${#BOARDS[@]}" -gt 1 ]; then
    echo "Found more than one Klipper board; using ${BOARDS[0]}."
    echo "Edit the serial: line in $CFG if that's the wrong one."
  fi
  sed "s#^serial: .*#serial: /dev/serial/by-id/${BOARDS[0]}#" \
    "$HERE/klipper/cnc-accel.cfg" > "$CFG"
  echo "Wrote $CFG for ${BOARDS[0]}"
fi

echo "Writing the cnc-accel service..."
sudo tee /etc/systemd/system/cnc-accel.service >/dev/null <<EOF
[Unit]
Description=Klipper, reading the CNC accelerometer for gsender-recorder
After=network.target

[Service]
Type=simple
User=$USER
SupplementaryGroups=dialout
ExecStart=$VENV/bin/python $KLIPPER_DIR/klippy/klippy.py $CFG -a $SOCKET -l /tmp/cnc-accel.log
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable cnc-accel
sudo systemctl restart cnc-accel

# Point the recorder at it, unless accelerometers are already set up.
if sudo test -f "$ENV_FILE"; then
  if ! sudo grep -q '^ACCEL_SOURCES=.' "$ENV_FILE"; then
    sudo sed -i '/^ACCEL_SOURCES=/d' "$ENV_FILE"
    echo "ACCEL_SOURCES=spindle=$SOCKET|sensor=adxl345" | sudo tee -a "$ENV_FILE" >/dev/null
    echo "Added ACCEL_SOURCES=spindle=$SOCKET|sensor=adxl345 to $ENV_FILE"
  fi
  if [ -f /opt/gsender-recorder/gsender_recorder.py ]; then
    sudo install -m 755 "$HERE/gsender_recorder.py" /opt/gsender-recorder/gsender_recorder.py
    sudo systemctl restart gsender-recorder || true
  fi
else
  echo "Run install.sh too, to set up the recorder itself."
fi

echo
echo "Waiting for Klipper to start..."
sleep 8
echo
python3 "$HERE/gsender_recorder.py" --test-accel --accel "spindle=$SOCKET|sensor=adxl345" || {
  echo
  echo "The accelerometer isn't answering yet. Klipper's log says why:"
  echo "  tail -n 40 /tmp/cnc-accel.log"
  echo "If it mentions a protocol or version mismatch, reflash the board"
  echo "(see 'Accelerometer' in README.md)."
  exit 1
}
echo
echo "Done. Klipper log: /tmp/cnc-accel.log    Config: $CFG"
