cat <<'EOF' > /home/robert/Desktop/start_feather_logger.sh
#!/usr/bin/env bash
set -u

APP_DIR="/home/robert/Desktop"
PY="/usr/bin/python3"
SCRIPT="$APP_DIR/feather_logger.py"

hdmi_connected=0
for status_file in /sys/class/drm/card*-HDMI-A-*/status; do
  if [[ -r "$status_file" ]] && [[ "$(<"$status_file")" == "connected" ]]; then
    hdmi_connected=1
    break
  fi
done

if [[ "$hdmi_connected" -eq 1 ]] && command -v xinit >/dev/null 2>&1; then
  exec /usr/bin/xinit "$PY" "$SCRIPT" -- :0 vt1
else
  exec "$PY" "$SCRIPT" --no-gui
fi
EOF
chmod +x /home/robert/Desktop/start_feather_logger.sh