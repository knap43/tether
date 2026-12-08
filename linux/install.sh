#!/bin/sh
# Installs Tether for the current user (Arch Linux, GNOME).
set -eu

here=$(cd "$(dirname "$0")" && pwd)
lib="$HOME/.local/lib/tether"
bin="$HOME/.local/bin"
units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
ext_uuid="tether@tether.local"
ext_dir="${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$ext_uuid"

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }

if ! python3 -c 'import cryptography, aiohttp, gi; gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1")' 2>/dev/null; then
    say "Installing dependencies"
    sudo pacman -S --needed python-cryptography python-aiohttp python-gobject gtk4 libadwaita
fi
command -v pacat >/dev/null || {
    say "Installing pacat (plays the phone's audio)"
    sudo pacman -S --needed libpulse
}
{ command -v mpv >/dev/null && command -v yt-dlp >/dev/null; } || {
    say "Installing mpv and yt-dlp (play what the phone shares and shows)"
    sudo pacman -S --needed mpv yt-dlp
}

say "Installing daemon to $lib"
rm -rf "$lib"
mkdir -p "$lib" "$bin"
cp -r "$here/tether" "$lib/"
cat > "$bin/tether" <<EOF
#!/bin/sh
PYTHONPATH="$lib\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -m tether "\$@"
EOF
chmod +x "$bin/tether"

say "Installing systemd user service"
mkdir -p "$units"
cp "$here/systemd/tether.service" "$units/"
systemctl --user daemon-reload
systemctl --user enable --now tether.service
systemctl --user restart tether.service

say "Installing GNOME Shell extension"
rm -rf "$ext_dir"
mkdir -p "$ext_dir"
cp "$here/gnome-extension/$ext_uuid/"* "$ext_dir/"
# Declare compatibility with the running GNOME Shell version.
shell_ver=$(gnome-shell --version | grep -oE '[0-9]+' | head -1)
python3 - "$ext_dir/metadata.json" "$shell_ver" <<'PY'
import json, sys
path, ver = sys.argv[1:]
meta = json.load(open(path))
meta["shell-version"] = sorted(set(meta["shell-version"] + [ver]), key=int)
json.dump(meta, open(path, "w"), indent=2)
PY
gnome-extensions enable "$ext_uuid" 2>/dev/null ||
    say "Log out and back in, then run: gnome-extensions enable $ext_uuid"

say "Adding Tether to the app grid"
data="${XDG_DATA_HOME:-$HOME/.local/share}"
mkdir -p "$data/applications" "$data/icons/hicolor/scalable/apps"
sed "s|@BIN@|$bin/tether|" "$here/desktop/dev.tether.Tether.desktop" > "$data/applications/dev.tether.Tether.desktop"
cp "$here/desktop/dev.tether.Tether.svg" "$data/icons/hicolor/scalable/apps/"
update-desktop-database "$data/applications" 2>/dev/null || true

# The service writes Files → Scripts → “Send to <device>”, one per paired device.


if systemctl is-active --quiet firewalld 2>/dev/null; then
    say "firewalld is active; opening Tether's ports"
    sudo firewall-cmd --permanent --add-port=47290/udp --add-port=47291/tcp && sudo firewall-cmd --reload
elif command -v ufw >/dev/null && sudo -n ufw status 2>/dev/null | grep -q active; then
    say "ufw is active; opening Tether's ports"
    sudo ufw allow 47290/udp && sudo ufw allow 47291/tcp
elif [ -e /etc/NIXOS ]; then
    # NixOS's firewall drops everything unasked-for and is owned by the system configuration,
    # so a port opened here would vanish with the next rebuild.
    say "NixOS: other devices can't find or reach this one until its firewall lets Tether in. Add"
    printf '        networking.firewall.allowedTCPPorts = [ 47291 ];\n'
    printf '        networking.firewall.allowedUDPPorts = [ 47290 ];\n'
    say "to your configuration, then run: sudo nixos-rebuild switch"
fi

case ":$PATH:" in *":$bin:"*) ;; *) say "Add $bin to your PATH to use the tether command";; esac
say "Done. Install the app on your phone, open it, then open Tether from the app grid to pair"
