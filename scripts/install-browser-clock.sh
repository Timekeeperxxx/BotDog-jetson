#!/usr/bin/env bash
# Run as root from a reviewed release. The web backend stays unprivileged.
set -euo pipefail
[[ "$EUID" == 0 ]] || { echo "需要 root 安装" >&2; exit 1; }
service_user="$(systemctl show botdog-backend.service -p User --value)"
[[ "$service_user" =~ ^[a-z_][a-z0-9_-]*$ && "$service_user" != root ]]
id "$service_user" >/dev/null
helper=/usr/local/sbin/botdog-browser-clock
source_dir="$(cd "$(dirname "$0")" && pwd)"
rule="$(mktemp)"
trap 'rm -f "$rule"' EXIT
printf '%s ALL=(root) NOPASSWD: %s ""\n' "$service_user" "$helper" > "$rule"
chmod 0440 "$rule"
/usr/sbin/visudo -cf "$rule"
install -o root -g root -m 0755 "$source_dir/botdog_browser_clock.py" "$helper"
install -o root -g root -m 0440 "$rule" /etc/sudoers.d/botdog-browser-clock
