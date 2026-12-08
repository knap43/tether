# Tether

Your Android phone and your Linux computer or Mac, joined on the home network:

- **Clipboard sync** both ways (text).
- **Quick send** — push files from either side; they land in `~/Downloads/Tether` or the phone's `Download/Tether`.
- **Browse live** — the phone appears in GNOME Files; the computer appears in Android's Files app, every "open file" dialog, and Tether's own **Browse** screen.
- **Folder sync** — chosen folders kept identical on both devices, with deletions and conflicts handled.
- **Remote commands** — run your computer's saved commands from the phone (or, if you allow it, any shell command) and see the output.
- **Notifications** — `tether notify` pops a notification on the phone, handy at the end of long scripts.
- **Phone notifications on the desktop** — reply to messages from GNOME; dismissing on one side dismisses on the other.
- **Phone audio on the computer** — what the phone plays comes out of the computer's speakers (Linux).
- **Play on the computer** — share a link or a file to Tether and the computer plays the original, fullscreen; a page it can't fetch opens in its browser (Linux).
- **The computer's movies from the phone** — browse or search its Movies folder on the phone and play on the computer, picking up where you left off (Linux).
- **Remote** — the phone as a touchpad and playback keys for the computer (GNOME, off by default).
- **The computer's music from the phone** — browse its Music folder on the phone and play through its speakers, with the phone as the remote (Linux).
- **Stream the computer's music and movies** — play them on the phone itself, with lock-screen controls, or on another paired computer; what the phone can't play is converted as it goes, and films pick up where you left off on any device (Linux).
- **Phone screen on the computer** — what the phone shows appears live, fullscreen, with its sound (Linux).
- **Battery** — the phone's charge in the top bar and the window, with a low-battery warning.
- **Images on the clipboard** — copy a screenshot on one device, paste it on the other.
- **Transfer progress** — progress bars with Cancel on both sides.
- **Wake-on-LAN** — switch the computer on from the phone, which shows a sleeping computer as **Asleep**.

Everything travels over an authenticated, encrypted channel of its own (see `PROTOCOL.md`). No cloud, no accounts, no Google services — it runs fine on LineageOS and GrapheneOS.

```
linux/      Python daemon, CLI, GNOME Shell extension, installer
macos/      the same daemon with macOS backends, a Swift menu-bar app, installer — see macos/README.md
android/    Android app (Kotlin, no dependencies beyond kotlinx-serialization)
tests/      Linux end-to-end test and a Kotlin ⇄ Python interop test
```

## 1. Install on the computer (Arch, GNOME)

On a Mac, follow [macos/README.md](macos/README.md) instead, then continue at step 2.

```sh
cd linux
./install.sh
```

This installs the daemon to `~/.local/lib/tether` with a `tether` command in `~/.local/bin`, enables the `tether` systemd user service, and installs the GNOME Shell extension (a phone icon in the top bar). Each device you pair gets its own **Scripts → Send to *name*** in the Files right-click menu. It asks for `sudo` only to install `python-cryptography` and `python-aiohttp`, and to open ports 47290/udp and 47291/tcp if a firewall is active.

On Wayland a newly installed extension takes effect after you log out and back in; then run `gnome-extensions enable tether@tether.local` if the installer couldn't.

The installer also adds **Tether** to the app grid: a GTK window for everything below — pairing, sending files (or dropping them onto a device), shared and synced folders, phone commands, and settings. The top-bar menu opens it too, and `tether gui` from a terminal.

## 2. Build and install the phone app

You need JDK 17 and the Android SDK (platform 35).

**With Android Studio** (`android-studio` from the AUR): open the `android/` folder and press Run.

**From the terminal:**

```sh
sudo pacman -S jdk17-openjdk android-tools
# Android command-line tools: https://developer.android.com/studio#command-tools
sdkmanager "platforms;android-35" "build-tools;35.0.0"
export ANDROID_HOME=~/Android/Sdk          # wherever the SDK lives
cd android
./gradlew assembleDebug
adb install app/build/outputs/apk/debug/app-debug.apk
```

Open **Tether** on the phone and grant what it asks for: notifications, **All files access** (needed for browsing and sync), and **background activity**.

## 3. Pair

With both on the same network, run `tether pair` on the computer (or tap **Pair** next to the computer in the app's **Settings**). Both screens show a six-digit code; confirm on each side only if they match. Pairing requests started from the phone appear in the top-bar menu, or answer them with `tether accept`.

If discovery is blocked (guest networks, "AP isolation"), pair by address: `tether pair --addr 192.168.1.42` or **Pair by IP address** in the app.

### Several computers

Pair a second computer with the first, and the first **introduces** it to your phone (and your phone to it): the phone asks once, **Trust *laptop*?**, and from then on the two link directly, with every feature, whether or not the first computer is on. Computers accept introductions on their own; `tether set accept_introductions off` stops that. Unpairing a device on either side sticks — no later introduction brings it back until you pair it by hand.

## 4. Everyday use

| | On the computer | On the phone |
|---|---|---|
| Clipboard | Automatic | Computer → phone automatic; phone → computer via the app, the **Send clipboard** Quick Settings tile, the notification button, or **Send to computer** in the text-selection menu (or automatic — see below) |
| Send files | Right-click → Scripts → **Send to *device***; top-bar menu → Send files…; `tether send -d NAME FILE…` | Share sheet → **Send to computer**; **Send files** in the app |
| Browse | **Browse Files** beside a device in the Tether window, or `tether mount NAME`. Bookmark it in Files like any folder; or let Tether keep it in the sidebar under the device's current name: the **Sidebar** switch under Folders, or `tether sidebar add NAME` | **Browse** next to each computer in the app (open, download, upload, rename, delete), or Files app → the computer's name |
| Sync a folder | `tether sync add camera ~/Pictures/Phone` | **Settings → Sync a folder** → pick the folder → name it `camera` |

A sync folder must have the **same name** on both devices. Conflicting edits keep both versions: the older one is renamed `name.conflict-YYYYmmdd-HHMMSS.ext` and synced too. Shared folders for browsing are set with `tether share add NAME PATH` (default: your home folder) and **Share a folder** in the app (default: internal storage).

In the app's **Browse** screen, tapping a file streams it straight into whichever app opens it; **⋮ → Download** saves a copy to `Download/Tether`, and the toolbar uploads files or makes a folder in the folder you're in. Downloads and uploads show progress with Cancel, like any other transfer.

### Commands from the phone

Save commands on the computer; they appear as buttons under **Commands** on the app's main screen:

```sh
tether command add "Lock screen" 'loginctl lock-session'
tether command add "Suspend" 'systemctl suspend'
tether command list
tether command remove "Suspend"
```

To also type arbitrary commands on the phone, run `tether set remote_shell on` (off by default). Commands run as you, via your login shell (`$shell -l -c`, so fish/zsh/bash config applies) in your home folder, and are stopped after 120 s (`tether set command_timeout 300` to change). The phone shows exit status and up to 64 KiB of output. Each free-form command also raises a desktop notification, so nothing runs unnoticed. With the shell on, anyone holding your unlocked phone holds your account — keep a screen lock.

### Phone notifications, media, audio and battery

- **Notifications:** in the phone app, tap **Allow notification access**. Notifications then appear on the desktop; those from messaging apps get a **Reply** button. Turn individual apps off under **Settings → Apps** in the Tether window.
- **Suspend:** tap **Suspend** on the app's main screen and confirm. The screen then shows a button to wake the computer.
- **Phone audio:** tap **Phone audio** on the app's main screen, or the speaker button by the phone in the Tether window (or `tether audio on`). Android asks each time before it lets an app capture what it plays; accept, and the phone's sound plays on the computer through PipeWire (`pacat`) as uncompressed 48 kHz stereo, about 1.5 Mbit/s. The phone goes quiet meanwhile unless you turn off **Settings → Silence this phone while streaming**. Volume: the slider under your computer in the app, or **Quieter**/**Louder** in the notification, sets the computer's own output volume (PipeWire, via `wpctl`) and follows it when you change it there; `tether audio volume 60` does the same. Stop it from the notification, the app, or the window. Apps that forbid capture (some streaming apps, calls) aren't heard. To refuse it, turn off **Settings → Play phone audio here** (or `tether set phone_audio off`).
- **Play on computer:** in any app, share a link (NewPipe, a browser) or a video or music file, and pick **Play on computer**; a file manager also offers it under "Open with". The computer plays the original through `mpv` and `yt-dlp`: links stream straight from the web, files are read from the phone as needed, so you can seek without copying them. Video opens fullscreen (`f` or `Esc` leaves it, `q` closes it); music gets a small window. A link can take some seconds to start, and the window appears with the first frame. A page `yt-dlp` can't read, such as a site behind a login, opens in the computer's browser instead, so log in there once, and use the **Remote** that opens on the phone to press play. To refuse it, turn off **Settings → Play what the phone shares** (or `tether set phone_play off`).
- **Controlling playback:** whatever plays this way, video or music, can be controlled from the phone. A notification with Play/Pause and Stop stays up while it plays, and **Now playing** (on the app's main screen, or the notification; it also opens when you share something) has seeking, skipping and volume. The player's own keys still work at the computer.
- **Music:** tap **Music** on the app's main screen to browse its Music folder (`tether set music_dir ~/Somewhere` for another one). Tap a track to play it and the rest of its folder through the computer's speakers, or the play button by a folder for everything inside it; the phone shows what's playing and controls it. Its volume slider is the computer's own volume. It uses the same switch as **Play on computer**.
- **Movies:** tap **Movies** on the app's main screen to browse the computer's `~/Movies` (or, without one, its Videos folder; pick another with **Settings → Movies folder** in the Tether window, or `tether set movies_dir ~/Somewhere`). The search field looks through the whole library, folder names included, ignoring case, accents and punctuation. Tap a film and it plays fullscreen on the computer, and the phone opens **Now playing**, with next and previous for the rest of its folder, as in the notification. Anything under an hour counts as an episode, so the next one in the folder follows it, in season and episode order where the names say so; a longer film stops at its end. How far you got is logged on the computer in `~/.local/share/tether/movie_progress.json`: each film shows it, the top of the library lists the latest three under **Continue watching**, and tapping one offers to resume or start over. A film counts as watched from 95% on. It uses the same switch as **Play on computer**.
- **Remote:** when a link opens in the computer's browser, this opens by itself with a touchpad and the keys for playing things: move with a finger, tap to click, scroll with two fingers, plus Space, the arrows, F, Esc, F5 to reload a page, and a slider for the computer's volume. It's off by default, since it hands the phone your mouse: turn on **Settings → Let the phone use mouse and keyboard** (or `tether set phone_remote on`). Needs GNOME.
- **Playing them on the phone, or another computer, instead:** at the top of **Music** and **Movies** on the phone, switch from the computer's name to **This phone**, and what you tap plays on the phone (the choice is remembered for each). A film fills the screen, its controls a tap away, and pauses if you leave it; Back ends it. Music plays on with the screen off, with its controls in the notification shade and on the lock screen, and stops for calls and when headphones come out. Nothing is copied: files the phone can play as they are stream as they are, so seeking is instant; the rest (WavPack, APE or WMA music; DTS or AC-3 sound, MPEG-2 or 10-bit H.264 video, and the like) the computer converts with `ffmpeg` as you watch, and a seek starts the conversion again from there. How far you got goes back to the computer, so **Continue watching** is the same everywhere. On another computer, open the Tether window and press the **Music and Movies** button by the computer that has them (or `tether stream thinkpad movies` to list, `tether stream thinkpad movies "Show/Episode 1.mkv"` to play); it plays here in `mpv`, which needs no converting. To refuse all of it, turn off **Settings → Let paired devices stream music and movies** (or `tether set media_stream off`).
- **Phone screen:** tap **Show screen** on the app's main screen, or the screen button by the phone in the Tether window (or `tether screen on`). Android asks each time; accept, and the screen opens fullscreen on the computer through `mpv` (or `ffplay`), upscaled by the GPU, as H.264 of up to 1920 pixels on the long edge at 30 frames a second and up to 10 Mbit/s, following the phone when it turns. The phone's sound comes along as with phone audio, and stops with the picture; the picture is held back to stay in step with it (if they still seem apart, `tether set screen_sync_ms 40` delays the picture further, and a negative value less). Stop it by closing the player with `q`, from the notification, the app or the Tether window, or with `tether screen off`. Apps that protect their content (banking, some streaming apps) show black. To refuse it, turn off **Settings → Show phone screen here** (or `tether set phone_screen off`).
- **Battery:** shown next to the phone in the top-bar menu and the Tether window; a notification warns at 15%.

### Wake-on-LAN

Whenever the phone connects, the computer tells it the hardware address of each network card. When the computer is asleep or off, its card in the app shows **Wake up**.

A Linux computer tells its devices just before it suspends, so the phone shows it as **Asleep** right away, and it reconnects on its own when it wakes. A computer that drops off without a word (a Mac, a power cut) is caught when you turn the phone's screen on or open the app.

On the computer, check and enable it once (Settings → Wake on LAN in the Tether window does the same):

```sh
tether wol           # status of each interface
tether wol enable    # turns on magic-packet wake for the wired connection (NetworkManager)
```

Also enable **Wake on LAN** (sometimes “Power on by PCI-E”) in the BIOS/UEFI. Wake works reliably over Ethernet; most Wi-Fi cards can't be woken. Packets go to the home network's broadcast address, so the phone must be on the same network.

### Notifications to the phone

```sh
tether notify "Backup finished" "312 files, no errors"
make && tether notify "Build passed" || tether notify "Build failed"
```

Other commands: `tether status`, `tether clip "text"`, `tether unpair NAME`, `tether set clipboard off`.

### Automatic clipboard from the phone

Android lets apps read the clipboard only while they're on screen. To lift that for Tether, enable USB debugging, connect the phone, and run once:

```sh
adb shell pm grant dev.tether android.permission.READ_LOGS
adb shell appops set dev.tether SYSTEM_ALERT_WINDOW allow
```

Then tap **Restart Tether** in the app. Whenever you copy something, Tether briefly flashes an invisible window to read it and send it on.

### The window's look

On desktops where libadwaita's look is out of place, the window can be restyled:
`TETHER_COLOR_SCHEME=light` (or `dark`) forces its colour scheme, and a stylesheet at
`~/.config/tether/style.css` is loaded above the theme. Both are optional.

`TETHER_FEATURES` limits which controls the window shows, for setups that use only part of Tether:
a comma-separated list of `clipboard`, `files`, `notifications`, `media`, `commands` and `wol`
(e.g. `TETHER_FEATURES=clipboard,files`). Unset, everything is shown. It hides controls only; the
service still follows its own settings.

## Security

- Each device has a P-256 identity key (on the phone it lives in the Android Keystore). Sessions use an ephemeral ECDH handshake, signed by those keys, and AES-256-GCM.
- Pairing is protected against interception by the six-digit code, which is derived from the handshake itself.
- Unpaired devices can do nothing but ask to pair. An introduced device is trusted only once both sides agree and it proves it holds the key a paired computer vouched for. A paired phone may run only the commands you saved, unless you turn on `remote_shell`. Browsing is confined to the folders you share; `..` and symlinks leading outside are refused.
- The Files bridge on the computer listens only on 127.0.0.1, behind a random token in the URL. `…/Phone/` is the connected phone (its folder itself when it shares just one); the bridge's top level lists every connected device and its shares.
- Password managers that mark copies as secret are not synced from GNOME.

## Troubleshooting

- Logs: `journalctl --user -u tether -f` on the computer; `adb logcat -s Tether` on the phone.
- Not connecting: check that both are on the same network and that ports 47290/udp and 47291/tcp are open. To skip discovery entirely, add `"static_peers": ["192.168.1.42:47291"]` to `~/.config/tether/config.json` and restart the service.
- The phone disconnects when idle: allow background activity in the app, and on some ROMs exempt Tether from battery optimisation in Settings.

## Limits

- The clipboard carries text and images (up to 16 MB), not files.
- Sync works across any number of devices that use the same folder name, directly linked or through another device; very large folders (tens of thousands of files) send sizeable indexes.
- Introductions come from Linux computers; a Mac neither makes nor accepts them yet, so pair it with the phone directly.
- Phone audio is Linux only for now, and plays one phone at a time; latency is about a sixth of a second, growing to under half a second on a choppy network, so video on the phone may look slightly ahead of its sound.
- Showing the phone's screen is Linux only for now, and shows one phone at a time; it only shows, so you can't control the phone from the window.
- Android's shared storage is case-insensitive; two files differing only in case on Linux will collide there.

## Development

```sh
python3 linux/tests/test_e2e.py     # two Linux daemons: pairing, clipboard, send, browse, WebDAV, sync, commands, reconnect
python3 linux/tests/test_web.py     # three daemons: introductions, browsing every device, the Files sidebar
python3 linux/tests/test_sync_web.py # folder sync among three devices, linked in a mesh and in a chain
tests/interop/run.sh                # the Android app's Kotlin core against the Linux daemon (needs kotlinc)
linux/tests/dbus/run.sh            # real D-Bus: desktop notifications via gdbus (fake service)
python3 linux/tests/test_parsers.py # parsers for wpctl and gdbus output
python3 linux/tests/test_screen.py  # the screen viewer and direct play: display lookup, feeding a real process, file ranges
python3 linux/tests/test_music.py   # the music and movie folders, watching progress, and real mpv players steered over their sockets
python3 linux/tests/test_stream.py  # streaming them: what's sent as it is or converted (real ffmpeg), windows, pulls, progress, the mpv server
dbus-run-session -- xvfb-run -a env GDK_BACKEND=x11 python3 linux/tests/gui_snapshot.py shots/
                                    # drives the GTK window against real daemons and saves a PNG of each page
```
