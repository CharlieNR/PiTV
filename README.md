# PiTV

Turn a Raspberry Pi connected to your TV into a useful TV hub: control TV power and HDMI inputs, browse screensavers and games, play music from Apple devices as an AirPlay speaker, mirror their screens with AirPlay, and optionally control it from Apple Home using Homebridge.

PiTV also includes admin and guest web pages. The guest page is handy when friends or family want a simple remote on their phones without needing SSH access.

## Contents

- [Features](#features)
- [System architecture](#system-architecture)
- [Installation](#installation)
- [Getting started](#getting-started)
- [Command reference](#command-reference)
- [Troubleshooting and fixes](#troubleshooting-and-fixes)
- [FAQ](#faq)
- [Moving to a new SD card](#moving-to-a-new-sd-card)

## Features

- **TV controls and standby sleep:** power and HDMI input switching through HDMI-CEC. When the TV enters standby, PiTV exits its current foreground activity, clears the display and sleeps its render loop; it resumes on the home screen when the TV powers on. The Raspberry Pi and its CEC/web/Homebridge wake controls remain running, so this is not an operating-system shutdown. Requires the TV and HDMI path to report CEC power state reliably.
- **On-screen menu:** Version 2 is the factory-default image-led TV interface, drawing directly to the Linux framebuffer (no desktop required). Its home screen has an animated game carousel with page dots, five quick shortcuts and a persistent Recently Played row. Carousel autoplay and interval are configurable. The Settings tab provides nested on-TV menus for controllers, player PINs, guest access, system updates/restarts and logs. Version 1 remains available as the Classic backup. Choose either with `screen version 1` or `screen version 2`; the setting persists and takes effect after restarting `pitv-menu.service`.
- **Apple Home (optional):** a Homebridge TV tile for power, inputs and remote-key navigation, plus Guest Mode, Kill Switch and Joke Mode switches.
- **Admin page:** manage accounts and TV controls from a browser.
- **TV announcements:** send a full-screen message from the admin page. It covers whatever is on the TV and pauses a running game, and only works while the TV is on.
- **Auto-rollback (off by default):** can go back to the previous version if an update stops the menu from starting. [How to turn it on](#auto-rollback-off-by-default).
- **Guest page:** let friends use a phone-friendly remote when Guest Mode is enabled.
- **Game controllers:** optional Bluetooth controllers and game input support. The V2 Settings menu can scan and pair Bluetooth gamepads; deployment installs `bluez` and `python3-evdev` through the system package manager if needed.
- **Imposter party game:** built-in multiplayer word-bluffing game. Its join QR is generated as a PNG and displayed as real pixels through the Linux framebuffer image viewer, with PIN verification, secret roles, timed voting and animated results.

## System architecture

PiTV is one Raspberry Pi Zero 2 W on one HDMI cable. Everything else is software on that Pi, plus whatever the household already owns (TV, Sky Q box, iPhones, gamepads). The diagrams below are drawn from the code as it stands; the table after them explains why each connection exists.

### Hardware: what is physically connected

```mermaid
flowchart LR
  subgraph LAN["Home Wi-Fi"]
    IPHONE["iPhone / iPad<br/>AirPlay sender, Apple Home"]
    BROWSER["Phone / laptop browser<br/>admin or guest page"]
    SSHC["Computer with SSH<br/>screen CLI"]
  end

  PI["Raspberry Pi Zero 2 W<br/>console only, no desktop"]
  TV["TV"]
  SKY["Sky Q box"]
  PAD["Gamepads<br/>USB or Bluetooth"]
  KBD["USB keyboard<br/>optional"]
  TVREMOTE["TV remote"]

  PI == "HDMI: picture + sound + CEC" ==> TV
  SKY == "HDMI: picture + CEC" ==> TV
  TVREMOTE -. "IR" .-> TV
  PAD -- "USB / Bluetooth HID" --> PI
  KBD -- "USB HID" --> PI
  IPHONE -- "Wi-Fi: AirPlay, HomeKit" --> PI
  BROWSER -- "Wi-Fi: HTTP" --> PI
  SSHC -- "Wi-Fi: SSH" --> PI
```

The Pi needs no IR blaster, relay or capture card: one HDMI cable gives it the screen, the speakers and the CEC bus that every other HDMI device (here the Sky Q box) shares.

### Software on the Pi

```mermaid
flowchart TB
  subgraph CLIENTS["Network clients"]
    HOMEAPP["Apple Home"]
    WEBC["Browsers"]
    APLAY["AirPlay sender"]
    SSH["SSH user"]
  end

  subgraph FRONT["Front-end processes"]
    PLUGIN["Homebridge<br/>+ homebridge-pitv-tv"]
    PORTALS["guest-portal.py<br/>:8080 guest, :80 admin"]
    CLI["screen CLI, remote.py<br/>pin-admin, guest-admin, pitv-config"]
  end

  subgraph CHAN["Local command channels"]
    UDP["UDP 127.0.0.1:8129<br/>HMAC-signed"]
    FIFO[["/tmp/tv_menu.fifo<br/>mode 0660"]]
  end

  TVM["tv_menu.py — pitv-menu.service on tty1<br/>owns CEC, display, input routing"]

  subgraph KIDS["Child processes of tv_menu"]
    GAMES["Games + screensavers"]
    MAPPER["controller-to-keys.py"]
    SHAIR["shairport-sync + nqptp"]
    UXP["UxPlay"]
    CECCMD["cec-cmd.sh"]
  end

  subgraph DEV["Kernel devices"]
    CECDEV["CEC adapter"]
    FB["/dev/fb0 + KMS"]
    INPUT["/dev/input/event*"]
    UINPUT["/dev/uinput"]
    AUDIO["ALSA HDMI audio"]
  end

  subgraph STORE["State"]
    DURABLE[("~/.pitv/pitv-state.json")]
    MARKERS[("/tmp status markers")]
  end

  MAINT["pitv-maintenance<br/>root, fixed actions"]

  HOMEAPP -- "HomeKit" --> PLUGIN
  WEBC -- "HTTP" --> PORTALS
  SSH --> CLI
  APLAY -- "AirPlay audio" --> SHAIR
  APLAY -- "AirPlay mirroring" --> UXP

  PLUGIN --> UDP
  PORTALS --> UDP
  PORTALS --> FIFO
  CLI --> FIFO
  UDP --> TVM
  FIFO --> TVM

  CECDEV <--> TVM
  INPUT --> TVM
  TVM --> FB
  TVM --> UINPUT
  TVM -- "sudo -n" --> MAINT
  TVM --> KIDS

  CECCMD --> CECDEV
  INPUT --> MAPPER
  MAPPER --> UINPUT
  UINPUT --> GAMES
  GAMES --> FB
  UXP --> FB
  SHAIR --> AUDIO

  TVM <--> DURABLE
  PORTALS <--> DURABLE
  CLI <--> DURABLE
  TVM --> MARKERS
  PORTALS <--> MARKERS
  MARKERS -- "polled" --> PLUGIN
  DURABLE -- "control key only,<br/>via sudo -n reader" --> PLUGIN
```

Read it top to bottom: people reach a front-end process, every front end talks to `tv_menu.py` through one of two local channels, and only `tv_menu.py` and its children touch the hardware. Status flows back up through the state files.

### How a command reaches the TV

Every input path ends up in one of two places: the menu's `input_queue`, or the CEC bus. Only `tv_menu.py` decides which.

```mermaid
flowchart TB
  subgraph SRC["Sources"]
    A1["TV remote<br/>CEC key presses"]
    A2["Gamepad<br/>evdev"]
    A3["Apple Home / Control Centre<br/>via Homebridge plugin"]
    A4["Guest / admin portal"]
    A5["screen CLI / remote.py<br/>over SSH"]
  end

  A1 --> CECL["listen_cec_remote"]
  A2 --> PADL["listen_controllers<br/>gated by controller_mode"]
  A3 -- "PITV1 ts nonce hmac payload" --> UDPL["listen_cec_udp<br/>CommandVerifier"]
  A4 -- "power, input,<br/>guest mode, Sky" --> UDPL
  A4 -- "D-pad keys, typed keys,<br/>PAIR_SHOW, PIN_SHOW,<br/>ANNOUNCE (admin only)" --> FIFOL["listen_fifo"]
  A5 --> FIFOL

  UDPL -- "rejects unsigned, stale,<br/>replayed, wrong key" --> DROP["dropped + counted"]
  UDPL -- "KEY token" --> ROUTE
  FIFOL --> ROUTE
  CECL --> Q
  PADL --> Q

  ROUTE{"route_remote_key"}
  ROUTE -- "external game running" --> INJ["_remote_inject / _inject_char<br/>→ /dev/uinput → game"]
  ROUTE -- "Sky mode on and TV on Sky input<br/>or Sky 'always'" --> SKYTX["Sky key<br/>CEC 0x44 / 0x45 to Sky"]
  ROUTE -- "otherwise" --> Q["input_queue<br/>→ menu or built-in game"]
  ROUTE -- "HOME" --> HOMEK["switch TV to Pi input<br/>+ back to menu"]

  UDPL -- "TV_ON / TV_OFF" --> CECOUT["cec-cmd.sh on 0 / standby 0"]
  UDPL -- "CEC tx frame<br/>regex-whitelisted" --> CECOUT
  UDPL -- "KILL / JOKE / GUEST" --> MODES["kill switch, joke mode,<br/>guest mode"]
  FIFOL -- "PAIR_SHOW / PIN_SHOW" --> OVER["connection-password /<br/>PIN overlay on the TV"]
  FIFOL -- "ANNOUNCE<br/>refused unless the TV is on" --> ANN["Announcer<br/>pauses the game, covers the screen"]
  SKYTX --> CECOUT
  HOMEK --> CECOUT
  CECOUT --> BUS(("CEC bus<br/>TV + Sky Q"))
```

Gamepads during an external game take a different route: `listen_controllers` stops injecting (`controller_mode = GAME_EXTERNAL`) and `controller-to-keys.py` reads the pads itself and types real keys through `/dev/uinput`.

While an announcement is up, `route_remote_key` passes nothing on: Back, Home or Select takes the message down and every other key is ignored, so nothing reaches the paused game.

### How an announcement covers the screen

```mermaid
sequenceDiagram
  participant Web as Admin page / screen announce
  participant Menu as tv_menu.py (Announcer)
  participant App as Game or UxPlay
  participant HW as HDMI hardware planes

  Web->>Web: refuse if /tmp/pitv-tv-state is not "on"
  Web->>Menu: ANNOUNCE {id, text, seconds} over the FIFO
  Menu->>Menu: refuse if the TV is not on, or PiTV is locked down
  Menu->>App: SIGSTOP (games and screensavers only)
  Menu->>App: borrow its display handle (pidfd_getfd), if it has one
  Menu->>HW: show the message on a spare plane above everything
  Menu-->>Web: /tmp/pitv-announcement.json: shown, or why not
  Note over Menu,HW: until the time is up, Back is pressed or the TV goes off
  Menu->>HW: switch that plane off
  Menu->>App: SIGCONT
```

SDL games and Screen Mirror drive the display hardware directly, so anything written to `/dev/fb0` would be hidden behind them. The message therefore goes on a separate hardware layer above them, and nothing underneath has to be redrawn afterwards.

### How state flows back

```mermaid
sequenceDiagram
  participant Remote as TV remote
  participant TV
  participant CEC as listen_cec_remote
  participant File as /tmp/pitv-tv-state
  participant Plugin as Homebridge plugin
  participant Home as Apple Home

  loop every 5 s
    CEC->>TV: pow 0 (CEC Give Power Status)
    TV-->>CEC: power status on / standby
  end
  Remote->>TV: power off (IR)
  TV-->>CEC: report power: standby
  CEC->>File: write "off"
  CEC->>CEC: TV-follow standby, menu sleeps
  Plugin->>File: poll
  Plugin->>Home: Active = 0
```

The same pattern carries Guest Mode (`/tmp/pitv-guest-mode`), Joke Mode (`/tmp/pitv-joke-mode`) and the guest lock (`/tmp/pitv-guest-lock`): `tv_menu.py` or a portal writes the marker, and the Home switch or the portal page reads it, so every surface shows the same state within one poll.

### Why each connection exists

| Connection | Transport | What travels on it | Why it is needed |
| --- | --- | --- | --- |
| Pi ↔ TV | HDMI cable | Picture, sound, CEC | The only physical link. CEC on the same cable is what lets the Pi switch the TV on and off, change inputs and hear the TV remote without any IR hardware. |
| Pi ↔ Sky Q box | CEC (via the TV) | User Control frames `0x44`/`0x45`, standby | The Sky box is already on the bus, so PiTV can act as its remote with no extra hardware. Off until `screen sky on`; only tokens in `SKY_KEYS` are ever sent. |
| `listen_cec_remote` ↔ CEC adapter | Long-running `cec-client -d 8` | Key presses in, `pow 0` polls out, power and Active Source reports in | The menu must notice TV-remote keys and power changes made with the TV's own remote. A persistent client is the only way to receive unsolicited CEC traffic. |
| `tv_menu.py` → `cec-cmd.sh` | Child process | One-shot `cec-client -s` command (`on 0`, `standby 0`, `tx …`) | Only one process can own the adapter at a time, so the script kills any `cec-client` (including the listener, which restarts a second later), sends the frame and exits. Output is discarded so it cannot draw over the menu. |
| Gamepads → `/dev/input/event*` | USB / Bluetooth HID (pairing via `bluetoothctl` in Settings) | Button and axis events | Both the menu listener and the game mapper read pads directly through evdev; there is no desktop or input stack in between. |
| `controller-to-keys.py` / `tv_menu.py` → `/dev/uinput` | Virtual keyboard | Real key events | Terminal and SDL games only understand a keyboard. uinput makes the pad, the SSH remote and the web D-pad look like one. Requires `./setup-input.sh`, otherwise games silently ignore input. |
| `pitv_tvui.py`, screensavers, console games → `/dev/fb0` | Framebuffer writes (RGB565 packing in `pitv_rgb565.so` when built) | Rendered frames | There is no X11 or Wayland on the Pi; drawing straight to the framebuffer on tty1 keeps the Zero 2 W fast enough and boots straight into the TV interface. |
| `pitv_overlay.py` → KMS overlay plane, or `/dev/fb0` without KMS | DRM ioctls, through the running program's own display handle when it holds the screen | Announcement picture | Only one program at a time may change the display. Borrowing the handle of a child process is what lets PiTV draw above a game or mirrored video without closing it. |
| UxPlay → KMS (`kmssink`, vc4) or `/dev/fb0` (`fbdevsink`) | GStreamer, V4L2 hardware decode | Mirrored video | Hardware decode onto a KMS plane is the only way a Zero 2 W keeps up with mirroring; `fbdev` is the fallback when KMS fails. |
| iPhone → `shairport-sync` | AirPlay 2 over Wi-Fi, timed by `nqptp` | Audio | Stream Music must appear as a *speaker*, never under Screen Mirroring, so it uses Shairport alone. AirPlay 2 needs `nqptp` for PTP timing. |
| iPhone → UxPlay | AirPlay mirroring over Wi-Fi | Video + audio | A separate receiver with its own device ID so iOS never merges it with the speaker. The two receivers never run together. |
| Homebridge plugin → `listen_cec_udp` | UDP `127.0.0.1:8129`, HMAC-signed | `TV_ON`/`TV_OFF`, `CEC tx …`, `KEY …`, `KILL_*`, `JOKE_*`, `GUEST_*`, `SKY_*` | Homebridge runs sandboxed (`ProtectSystem=strict`) and cannot write the `/tmp` FIFO, but it can always send a localhost datagram. Signing stops any other local process from driving the TV; the nonce stops replay. |
| Homebridge plugin → control key | `sudo -n /usr/local/bin/pitv-read-control-key` | `CONTROL_KEY` only | The key lives in the private state file. A fixed sudo rule lets the Homebridge user read that one field and nothing else (no accounts, no PINs). |
| Homebridge plugin → `/tmp/pitv-tv-state`, `-guest-mode`, `-joke-mode` | File polling | `on`/`off` | Keeps the Home tiles in step with changes made by the TV remote, the portals or the CLI, which never go through Homebridge. |
| Apple Home ↔ Homebridge | HomeKit (HAP) on the LAN | TV power, input, remote keys, switches | The TV is published as an *external* accessory so it shows as a proper TV tile and drives the Control Centre remote. |
| Browser → portals | HTTP on `:8080` (guest) and `:80` (admin) | Sign-in, controls, `/state` polls every 3 s | Lets people without SSH use a phone as a remote. Guests are gated by Guest Mode, the TV-shown connection password, the lock switch and the optional `screen network allow` list. |
| Portals → `listen_cec_udp` | Signed UDP | `TV_ON`/`TV_OFF`, input switch (`CEC tx 1f:82:…`), `GUEST_ON`/`GUEST_OFF` (admin only), Sky keys | Same signed channel as Homebridge, so there is one authenticated path for anything that touches the CEC bus or Guest Mode. |
| Portals, `screen` CLI, `remote.py` → `/tmp/tv_menu.fifo` | Named pipe, mode 0660 | Menu tokens, typed keys, `PAIR_SHOW`, `PIN_SHOW`, `PINKEY`, `ANNOUNCE`, CLI commands | The simplest local channel for processes running as the PiTV user. 0660 keeps it to the PiTV user and group, because during a game it is a path to typing into that game. |
| `tv_menu.py` → `pitv-maintenance` | `sudo -n` with an exact argument whitelist | `status`, `restart-menu`, `reboot`, `complete-shutdown`, `update experimental`, `update main`, `update HOMEBRIDGE` | The Settings menu needs a few root actions. A root-owned helper with fixed arguments means the menu never passes a shell command or free-form name to a privileged process. |
| Every component → `~/.pitv/pitv-state.json` | File, `flock`-protected, 0600 | Accounts, PBKDF2 hashes, PINs, emergency code, control key, settings, lock state | One durable store survives reboots and updates and is never committed. A lockdown is restored from it at boot. Legacy split files are imported once. |
| `tv_menu.py` / portal → `/tmp/pitv-imposter-state.json` | File, `flock`-protected | Imposter game state | The TV and the players' phones (served by the guest portal) see the same round. Kept in `/tmp` so a reboot starts clean. |
| `pitv_tvui.py` → `gateway.timeapi.world` | HTTPS, optional | Current UK time | Corrects the clock on a Pi with no RTC. The interface works without it. |
| GitHub Actions → release → `homebridge-ui.sh` | HTTPS download, SHA-256 + commit check | Pre-built Homebridge UI fork (`HOMEBRIDGE` branch only) | A Zero 2 W cannot build Angular, so the pinned fork is built on GitHub and only verified and installed on the Pi. |

### Processes and privileges

| Process | Started by | Runs as | Notes |
| --- | --- | --- | --- |
| `tv_menu.py` | `pitv-menu.service` (`Type=idle`, tty1, `Conflicts=getty@tty1`) | PiTV user | Owns the CEC bus, the framebuffer and the FIFO. `LimitNICE=-10` lets it start the AirPlay receivers at a higher priority than itself. |
| `guest-portal.py` | `pitv-guest.service` | PiTV user | Port 8080. |
| `guest-portal.py --admin` | `pitv-admin.service` | PiTV user | Port 80 via `CAP_NET_BIND_SERVICE`, never root. |
| Games, screensavers, `controller-to-keys.py`, `shairport-sync`, UxPlay, `cec-cmd.sh` | `tv_menu.py` | PiTV user | Children of the menu, so the menu can stop them when the TV goes to standby or `HOME` is pressed. |
| Homebridge + `homebridge-pitv-tv` | Homebridge's own service | Homebridge user | Sandboxed; talks to PiTV only through signed UDP and read-only `/tmp` markers. |
| `pitv-maintenance` | `sudo -n` from `tv_menu.py` | root | Fixed actions only (see `/etc/sudoers.d/pitv-maintenance`). |
| `nqptp` | `nqptp.service` | system | Timing for AirPlay 2. |

## Installation

### Requirements

A Raspberry Pi running Raspberry Pi OS or a compatible Debian-based system, a TV connected over HDMI, network access for setup, and terminal or SSH access to the Pi. Homebridge is needed only for Apple Home integration; `deploy.sh` installs it if it is missing. Some games and AirPlay mirroring need optional packages.

### 1. Install Git

On the Pi:

```bash
sudo apt update
sudo apt install -y git
```

### 2. Download PiTV

To get the newest changes, download the `experimental` branch:

```bash
git clone --branch experimental --single-branch https://github.com/CharlieNR/PiTV.git PiTV
cd ~/PiTV
```

For the more conservative `main` branch, replace `experimental` with `main` in the clone command. If you already have a PiTV checkout, skip cloning and open that directory.

### 3. Install and start PiTV

```bash
chmod +x deploy.sh setup-input.sh screen *.sh *.py
./deploy.sh
```

Follow the prompts. The installer copies PiTV into place, configures and restarts its services, and may install or update the software needed for AirPlay mirroring. It asks whether to reboot when finished; answer `Y` if you want to reboot immediately.

Run the installer as your normal Pi login user, not from an unrelated root shell.

The installer uses Raspberry Pi OS/Debian packages for system dependencies; it does not install these into the OS Python environment with `pip`. For the Settings menu's controller features it checks for BlueZ's `bluetoothctl` and Python's `evdev` input module and installs `bluez` / `python3-evdev` with `apt` only if missing. The carousel and nested Settings menus need no additional Python module beyond PiTV's existing V2 dependencies.

### 4. Optional: set up a game controller

If a controller works in the menu but not in games, run this once and reboot:

```bash
cd ~/PiTV
./setup-input.sh
sudo reboot
```

### 5. Check that PiTV is running

```bash
systemctl --no-pager --full status pitv-menu.service
systemctl --no-pager --full status pitv-admin.service
systemctl --no-pager --full status pitv-guest.service
```

The three services should show as running. The admin page is at `http://<pi-ip-address>/` and the guest page is at `http://<pi-ip-address>:8080/`. Replace `<pi-ip-address>` with the Pi's actual home-network address.

## Getting started

### V2 home screen and on-TV Settings

The V2 home screen puts the game carousel above the six shortcuts: Fire, Clock + Stars, Matrix Rain, Stream Music, Screen Mirror and Games. Stream Music makes PiTV an AirPlay **speaker** (audio only — it does not appear under Screen Mirroring); Screen Mirror shows your iPhone or iPad screen at its own shape, with black borders rather than stretching, and follows the device when you rotate it. The carousel moves between available games with a smooth regional transition; the active card is highlighted and marked by a brighter, wider dot. Games are included only if the corresponding executable is installed. Selecting a carousel or Recently Played entry still uses the existing game PIN prompt.

The home screen also records the most recently launched games locally in the PiTV state file. Entries are unique and newest-first, up to six games. The carousel's autoplay setting and interval persist through reboots and ordinary updates.

Open Settings by moving to **SETTINGS** in the V2 top navigation, or from a terminal run:

```bash
screen settings
screen settings carousel autoplay status
screen settings carousel autoplay off
screen settings carousel autoplay on
```

The Settings page is organised into submenus for Home Screen, Controllers, Player PINs, Guest Access, System & Updates and Logs. Controller pairing uses BlueZ's `bluetoothctl`; player and guest account actions use the same existing management tools as the CLI. Sensitive categories require the emergency/admin code. Replace the public default code before using the protected features. Updates and reboots show a confirmation screen and run through a restricted maintenance helper; the update helper preserves local edits in Git stash and backs up `~/.pitv` before deploying.

The display is built for V2. The classic Version 1 menu remains available as a rollback, but the new graphical Settings screen and game carousel are V2 features.

### Admin page

Open `http://<pi-ip-address>/` in a browser. Create an admin login from the Pi terminal:

```bash
screen admin password set <username> <password>
```

Replace the placeholders with your chosen credentials; don't type the angle brackets literally. Admin passwords must be at least eight characters. This command passes the password as an argument, so avoid sharing terminal screenshots or shell history containing credentials.

#### Announcements on the TV

Open the admin page and use the **TV announcement** card, or go straight to it:

```text
http://<pi-ip-address>/announce
```

`/announce?text=Dinner%20is%20ready` opens with the message filled in, which makes a handy bookmark. It is only sent when you press **Show on TV**, so a link on its own can't take over the TV. From a terminal:

```bash
screen announce "Dinner is ready!" 15
```

- **Only while the TV is on.** If it is off, or PiTV can't tell, nothing happens and you are told why.
- **Over anything:** the menu, games, screensavers, Stream Music, Screen Mirror and Sky. If the TV is on another input, PiTV borrows it and switches back afterwards.
- **Games pause** and carry on where they were, including the Imposter vote timer. AirPlay keeps playing underneath, because pausing it would disconnect the phone.
- Messages can be up to 120 characters and stay up for 3 to 60 seconds (10 by default). Emoji are left out because the TV font can't draw them.
- Back or Home on a remote or gamepad takes the message down early. So does **Clear**, or `screen announce clear`.
- Only admins can send them; guests can't.

### Guest page for friends and family

Create a guest account:

```bash
screen guest password set <name> <password>
```

Guest passwords must be at least six characters. The command also prints that guest's player PIN and an NFC sign-in link; keep both private.

Turn **Guest Mode** on from the Apple Home switch (if Homebridge is installed) or the admin page. Guests open `http://<pi-ip-address>:8080/`, enter their password, then follow the page's instructions to enter the short-lived connection code shown on the TV. Guest Mode must be on for guest sign-in to work.

To list or remove guests:

```bash
screen guest list
screen guest remove <name>
```

#### Typing into a PiTV game from a phone

When an external PiTV game is running, the guest and admin pages offer **Use phone keyboard**. Open it and claim access to type text into the game from your phone. Only one signed-in browser session can hold this access at once; competing sessions and other remote/game-controller input are blocked while it is held. Press **Done — release access** when finished. The lease also expires after 90 seconds without typing, and it is cleared when the game ends.

This is intended for games that accept console text input. It is not a way to type into the guest/admin sign-in forms, and it does not trigger Apple's native Control Centre Remote keyboard. When PiTV is waiting for a game PIN, signed-in guest and admin pages show a popup for 10 seconds. Tapping **Enter PIN** claims the on-TV keypad on a first-click-wins basis and opens a phone numpad. Every digit is forwarded immediately to the existing TV keypad; HomeKit remote, controller and web navigation input are ignored while the phone owns that PIN prompt. The lease is released when the keypad closes or advances to the next player's PIN, when the user cancels, or after 90 seconds. The emergency-code lock screen is not broadcast as a player-PIN prompt.

The on-TV PIN keypad can still be navigated with the Apple Remote's arrows, Select and Back controls when no phone has claimed it.

### Imposter party game

Select **IMPOSTER** at the top of the Games Library. Choose the number of players, then enter each player's unique six-digit PIN. The TV displays a QR code that players scan; each player enters their PIN again on their own phone. One person is randomly assigned the imposter and a different player chooses the category and then a word from that category. The imposter receives the category but never the secret word; the other players receive the word privately on their phones.

The built-in offline categories are Animals, Food & Drink, Countries, Nature & Weather, Space, Sports, Technology, Transport, Mythical Creatures and Everyday Objects. The TV tracks each player's turn. After one full round, select **GO ROUND AGAIN** to continue clue rounds with the same category and word, or select **VOTE**. Voting lasts 15 seconds; players can change their vote until the timer ends. The TV reveals the vote podium and then reveals the imposter, category and secret word. All game state and word lists stay on the Pi; no external game service is used.

### Set a personal emergency code

The default emergency unlock code for a fresh setup is **`000000`**. It can clear the local keypad lock and full lockdown. Because this is a public default, replace it with your own six-digit code before relying on the lock:

```bash
screen emergency set <your-six-digit-code>
screen emergency status
```

Choose a code different from every player's PIN. Older installations may still have the previous public default, `159753`, saved on disk; the status command recognises both public defaults so you can replace them.

### Apple Home / Homebridge (optional)

`deploy.sh` installs the official Homebridge package (Homebridge, its web UI and its own Node.js, from `repo.homebridge.io`) if the Pi doesn't have Homebridge yet. An existing Homebridge is left as it is. If the install fails, the rest of PiTV still deploys.

`deploy.sh` also installs or updates the PiTV plugin from the `homebridge-pitv-tv/` folder. On a new Homebridge, open `http://<pi-ip-address>:8581`, create your login, then open the **PiTV** plugin's settings and save them once to add the TV. If the TV tile is missing or doesn't respond after an update, check the Homebridge logs and restart Homebridge if needed.

#### Which Homebridge UI you get

The branch decides. Both use the same official Homebridge backend, and `source` in `homebridge-ui.json` is the only setting that differs:

| Branch | `source` | Homebridge web UI |
|---|---|---|
| `experimental` | `official` | The normal official release. |
| `HOMEBRIDGE` | `fork` | CharlieNR's fork, [homebridge-config-ui-x](https://github.com/CharlieNR/homebridge-config-ui-x). |

Switch with `screen update homebridge` or `screen update experimental`. Going back to `experimental` replaces the fork with the official release.

A Pi Zero 2 W can't build the fork itself, so:

1. `homebridge-ui.json` pins one exact commit of the fork.
2. The **Build Homebridge UI** GitHub workflow builds that commit and publishes it as a PiTV release (`homebridge-ui-<commit>`), with a SHA-256 checksum.
3. `deploy.sh` (and `screen homebridge install`) downloads that release, checks the checksum and the commit it was built from, and installs it into the copy of the UI that Homebridge runs, using that installation's own npm, exactly as the UI updates itself. If it's already installed nothing happens; if anything fails the current UI is left running.

The fork has the same version number as the official release it's based on, so the installer sets the UI's own **update policy** (`homebridgeUiUpdatePolicy`) to `none`. Otherwise "Update all" would replace the fork with the next official release. It backs up `config.json` to `config.json.pitv-backup` first and changes nothing else. Restoring the official release sets the policy back to `all`.

To move to a newer commit of the fork, change `commit` in `homebridge-ui.json` on `HOMEBRIDGE` and push. Wait for the workflow to finish, then update the Pi. The UI needs Node.js 22.12 or newer.

### Updating PiTV

After you have installed a version that includes these commands, update directly from the PiTV terminal:

```bash
screen update
```

This follows the `experimental` branch, which receives newer changes for testing. If the Pi is on the `HOMEBRIDGE` branch, it stays there. For the `main` branch instead, run:

```bash
screen update safe
```

The updater makes a private backup of your PiTV codes/accounts/settings before deployment, and backs up the shared Homebridge control key if it exists. These backups are saved under `~/pitv-update-backups/`, outside the Git repository. If it finds uncommitted edits in your PiTV checkout, it preserves them in Git stash rather than letting the update overwrite them. It does not automatically reapply those edits to new code.

**Your saved codes are not normally reset by updating.** PiTV's personal settings live on the Pi, separately from its source files, and deployment updates the programs. Valid saved emergency codes, player PINs, guest accounts and admin accounts are preserved. The updater also backs up the private settings before deploying as an extra recovery option.

For the very first upgrade from an older version that does not yet have `screen update`, back up settings and install the updater once:

```bash
BACKUP="$HOME/pitv-update-backups/bootstrap-$(date +%Y%m%d-%H%M%S)"
umask 077
mkdir -p "$BACKUP"
chmod 700 "$HOME/pitv-update-backups" "$BACKUP"
if [ -d "$HOME/.pitv" ]; then
  cp -a "$HOME/.pitv" "$BACKUP/pitv"
  chmod -R go-rwx "$BACKUP/pitv"
fi
if sudo test -f /etc/pitv/control.key; then
  sudo cp -p /etc/pitv/control.key "$BACKUP/control.key"
  sudo chown "$(id -u):$(id -g)" "$BACKUP/control.key"
  chmod 600 "$BACKUP/control.key"
fi

cd ~/PiTV
git status --short
git stash push --include-untracked -m "Backup local changes before PiTV update"
git pull --ff-only origin experimental
PITV_SKIP_REBOOT_PROMPT=1 ./deploy.sh
```

This keeps a private backup of the existing PiTV data and moves uncommitted repository edits into Git stash before pulling. If there are no local edits, Git may say there was nothing to stash; that is fine. If a pull or update fails, stop and read the error instead of resetting the repository or deleting configuration files.

### Auto-rollback (off by default)

PiTV can go back to the previous version by itself when an update stops the menu from starting. **It is off until you turn it on:**

```bash
screen rollback on
```

| Command | What it does |
|---|---|
| `screen rollback on` | Turn it on. It applies from the next update. |
| `screen rollback off` | Turn it off again. |
| `screen rollback status` | Show whether it is on and which version is saved. |
| `screen rollback now` | Go back to the saved version yourself (asks first). |

While it is on, each update saves the working version, installs the new one, then waits up to three minutes for the new menu to draw a screen and stay up for 20 seconds. If it doesn't, or the installation fails part-way, the saved version is put back and a message appears on the TV. The failed version is kept in `/opt/pitv.failed`.

It covers PiTV's own programs, the `screen` command and PiTV's services. It can't undo system packages, Homebridge or changes to your saved settings, and it can't help if the Raspberry Pi itself won't boot. Your `~/PiTV` checkout stays on the new version, so running `screen update` again retries it.

## Command reference

Run commands on the Pi as your normal PiTV user, usually over SSH or at the Pi's terminal. PiTV installs its own `screen` command; it is not the usual terminal-multiplexer program.

### TV and menu controls

| Command | What it does |
|---|---|
| `screen up` / `screen down` | Move up and down in the menu or current target. |
| `screen left` / `screen right` | Move left and right. |
| `screen enter` | Select the highlighted item. |
| `screen back` | Go back or delete, depending on the current screen. |
| `screen clear` | Leave or clear the current PiTV view. |
| `screen on` | Request TV power-on. |
| `screen off` | Request TV standby/off. |
| `screen status` | Ask the TV for its CEC power status; may report unknown if the TV doesn't answer. |
| `screen announce "<message>" [seconds]` | Show a full-screen message over anything on the TV and pause a running game. Only while the TV is on. |
| `screen announce clear` | Take the message down early. |
| `screen change` | Toggle between PiTV and Sky using the last detected input; if unknown, it switches to PiTV. |
| `screen change pi` | Switch to PiTV's configured HDMI input (HDMI 2 by default in this setup). |
| `screen change sky` | Switch to Sky's configured HDMI input (HDMI 1 by default in this setup). |
| `screen version` | Show the installed PiTV version. |

CEC depends on the TV, HDMI wiring and CEC settings. Selecting an input is not the same as controlling every button on a streaming stick.

### Screensavers, AirPlay and games

| Command | What it does |
|---|---|
| `screen fire [seconds]` | Run the fire screensaver. |
| `screen clock [seconds]` | Run the clock screensaver. |
| `screen matrix [seconds]` | Run the Matrix-style screensaver. |
| `screen music` | Start the AirPlay speaker (Shairport Sync) and its now-playing screen. |
| `screen mirror` | Start AirPlay screen mirroring (UxPlay). |
| `screen mirror output auto\|kms\|fbdev\|status` | Choose the mirroring video path. `auto` (default) uses the KMS hardware plane and falls back to the framebuffer if KMS fails; force `fbdev` if mirroring connects but the picture stays black. |
| `screen game <name>` | Launch a game if its executable is installed. Games require a player PIN. |
| `screen controller` | Scan for a Bluetooth controller for 60 seconds; put it into pairing mode first. |

The duration argument is optional; without it, a screensaver runs until stopped. Game names include `snake`, `tetris`, `invaders`, `breakout`, `shooter`, `tictactoe`, `tyrian`, `moonbuggy`, `boulderdash`, `2048`, `sudoku`, `minesweeper`, `curseofwar`, `nethack`, `crawl` and `dopewars`. Some names have aliases, and a game will not start if its software package is missing.

Optional game packages can be installed on a compatible Raspberry Pi OS release with:

```bash
sudo apt install -y vitetris ninvaders lbreakouthd chromium-bsu opentyrian moon-buggy cavezofphear supertux 2048 nudoku freesweep curseofwar nethack-console crawl dopewars
```

Package availability varies by OS release; some games may need extra repository components or may not be available.

### Player PINs

| Command | What it does |
|---|---|
| `screen pin assign <name>` | Create a PIN for a person, or show their existing PIN. |
| `screen pin assign <name> custom <six-digit-pin>` | Set a specific unused six-digit PIN. |
| `screen pin list` | List all player PINs. Keep the output private. |
| `screen pin remove <name>` | Remove a PIN. |
| `screen pin revoke <name>` | Alias for removing the PIN. |
| `screen pin rename <old-name> <new-name>` | Rename a person while keeping their PIN. |
| `screen pin guest rotate all` | Generate fresh PINs for all guest accounts. |

Player PINs unlock games; they are not the same as admin or guest web passwords.

### Emergency code and locks

| Command | What it does |
|---|---|
| `screen emergency status` | Check whether the emergency code is still one of the public defaults. |
| `screen emergency set <six-digit-code>` | Set a new emergency unlock code. |
| `screen unlock authorise <six-digit-code>` | Send the emergency code to clear full lockdown. |
| `screen joke on` | Enable Joke Mode: the TV goes to standby after a random 10–50 minutes, then the cycle repeats. |
| `screen joke off` | Disable Joke Mode. |
| `screen joke status` | Show whether Joke Mode is enabled. |

After three incorrect game PIN attempts, the game keypad locks. Repeated failed emergency-code attempts can trigger full lockdown. The emergency code is the recovery route, so choose a private code and remember it.

### Guest and admin accounts

| Command | What it does |
|---|---|
| `screen guest password set <name> <password>` | Create or update a guest; prints their player PIN and NFC sign-in link. Keep both private. |
| `screen guest list` | List guests, player PINs and NFC links. Keep the output private. |
| `screen guest remove <name>` | Delete a guest and their associated player PIN. |
| `screen guest code` | Show whether Guest Mode is on and whether a connection code is active. |
| `screen guest code show` | Ask the TV to display the connection code for 30 seconds. |
| `screen guest lock status` | Check whether guest controls are paused. |
| `screen guest lock on` | Pause guest controls without signing guests out. |
| `screen guest lock off` | Resume guest controls. |
| `screen guest kick all` | Sign out every guest immediately. |
| `screen admin list` | List administrator usernames. |
| `screen admin remove <username>` | Remove an administrator account. |

### Update commands

| Command | What it does |
|---|---|
| `screen update` | Back up device settings, then update from `experimental` (or `HOMEBRIDGE`, if the Pi is on it) and deploy it. |
| `screen update experimental` | The same, switching to `experimental` (official Homebridge UI). |
| `screen update homebridge` | The same, switching to `HOMEBRIDGE` (PiTV's Homebridge UI fork). |
| `screen update safe` | Back up device settings, then update from `main` and deploy it. |
| `screen rollback on\|off\|status\|now` | [Auto-rollback](#auto-rollback-off-by-default) after a failed update. Off by default. |

Updates do not intentionally reset your saved codes or accounts. Private settings backups are stored in `~/pitv-update-backups/`; local uncommitted code edits are preserved in Git stash.

### Remote and logs

| Command | What it does |
|---|---|
| `screen remote on` | Start the interactive keyboard forwarder; press Esc to exit. |
| `screen remote off` | Stop a background remote session if present. |
| `screen log` | Show the last 30 lines of the PiTV log. |
| `screen log tail` | Follow the log live; press Ctrl+C to stop. |
| `screen log show` | Print the current full log. |
| `screen log clear` | Clear the log. |
| `screen log copy` | Save a timestamped log copy in your home directory. |

---

<details>
<summary><strong>IF YOU HAVE A SKY Q, CLICK HERE (Experimental, not tested)</strong></summary>

Sky Q control is experimental and has not been confirmed on every setup. It uses HDMI-CEC, so it needs a compatible HDMI path and Sky's **Control other devices** setting enabled.

| Command | What it does |
|---|---|
| `screen sky status` | Show whether Sky control is enabled, the device address and where navigation keys are routed. |
| `screen homebridge status` | Show which Homebridge UI is installed, which one this branch chooses and the UI's update policy. |
| `screen homebridge install` | Install the Homebridge UI this branch chooses if it isn't already (`reinstall` forces it). |
| `screen homebridge restore-official` | Put the official Homebridge UI release back. |
| `screen sky on` | Enable Sky control using the default device address. |
| `screen sky on 3` | Enable with logical address 3, if that matches your Sky box. |
| `screen sky on 3 always` | Route navigation keys to Sky even when the active input isn't recognised as Sky. |
| `screen sky off` | Disable Sky control. |
| `screen sky <button>` | Send a supported button such as `guide`, `info`, `sky`, `back`, direction keys, `ok`, playback controls, channel up/down, colour buttons or digits 0–9. |
| `screen sky power on` | Request that the Sky box wakes. |
| `screen sky power off` | Request Sky standby. |

Start with `screen sky status`. Enable it only when you want to test it; use `screen sky off` to disable it again. Results depend on the Sky model and CEC configuration.

</details>

## Troubleshooting and fixes

### Login page goes white or does not sign in

An older version can show a blank page instead of returning to the login form in some browsers. The compatibility fix is included in the current `experimental` branch.

To install the fix:

```bash
cd ~/PiTV
git status --short
git pull --ff-only origin experimental
./deploy.sh
```

If local edits prevent the pull, back them up first; don't discard them blindly. Then deploy the updated branch and reload `http://<pi-ip-address>/`.

If the page still fails, collect recent admin logs:

```bash
sudo journalctl -u pitv-admin.service --since "15 minutes ago" --no-pager
```

Look for errors or a rejected cross-origin request. Never share passwords, session cookies, NFC links or emergency codes in bug reports.

### The menu appears frozen after leaving Music / AirPlay

An older version could leave the menu waiting for a key after exiting `screen music`, making the display appear frozen. The current code restores the menu's normal input behaviour when Music exits. This fix is in both branches; update and test the menu again after leaving Music.

To exit Music, use the remote's Back/Home control or the keyboard's `Esc`, `q`, or `b` key. If it still appears frozen after updating, collect:

```bash
screen log
tail -n 100 /tmp/shairport-sync.log   # Stream Music
tail -n 100 /tmp/uxplay.log           # Screen Mirror
sudo journalctl -u pitv-menu.service --since "15 minutes ago" --no-pager
```

### Admin or guest page won't load

```bash
sudo systemctl --no-pager --full status pitv-admin.service pitv-guest.service
sudo ss -ltnp | grep -E ':(80|8080)([[:space:]]|$)'
```

If a service has stopped, inspect its logs before restarting:

```bash
sudo journalctl -u pitv-admin.service -u pitv-guest.service --since "15 minutes ago" --no-pager
sudo systemctl restart pitv-admin.service pitv-guest.service
```

An "active" service status doesn't guarantee the web port is listening. Check both. A connection error immediately after restarting may be transient, so test again once restart has finished.

### Login says the password is wrong

- **Admin page:** use an admin account, not a guest account. Create/change it with `screen admin password set <username> <password>`.
- **Guest page:** enable Guest Mode, enter the guest password, and then follow the instructions for the connection code shown on the TV.
- After repeated failed attempts, PiTV may temporarily slow or block further attempts. Wait for the page's message instead of repeatedly submitting.

### Apple Home TV tile does nothing

Check Homebridge is running and the PiTV plugin is installed. Start with the Homebridge logs and:

```bash
sudo systemctl --no-pager --full status pitv-menu.service
screen log
```

If you deploy an update and the TV tile doesn't appear updated, restart Homebridge.

### Controller works in the menu but not in games

Run the optional input setup and reboot:

```bash
cd ~/PiTV
./setup-input.sh
sudo reboot
```

After reboot, check the controller mapper log:

```bash
cat /tmp/pitv-mapper.log
```

### Test TV-follow standby sleep

1. Run `screen status` and check that the TV is reported as on.
2. Run `screen off`. PiTV should leave its current activity, clear the display and enter low-activity sleep while the Raspberry Pi remains online.
3. Run `screen on`. The PiTV home screen should return without rebooting the Pi.
4. Repeat using the website remote, the Apple remote and the TV's physical remote. The physical remote depends on the TV reporting power state over HDMI-CEC, so allow several seconds for detection.
5. Run `screen log tail` and look for `TV is in standby; PiTV interface sleeping` and `TV is on; PiTV interface resumed`.

Automated tests check the state-change logic without hardware; this manual test is still necessary to verify the TV and HDMI-CEC connection.

### Test TV-follow standby sleep without waking the TV

1. While connected over SSH, run `screen status` and note the reported TV input.
2. Turn the TV off using the physical remote or `screen off`.
3. Run `screen status` again over SSH. It should report `PiTV interface: SLEEPING`, `PiTV menu service: active`, and `Raspberry Pi OS: RUNNING` after standby is detected.
4. `screen status` is read-only: it reports the last known HDMI-CEC power/input state and does not issue a CEC command, turn the TV on, or select an HDMI input.
5. Turn the TV back on later. PiTV's wake-state transition does not send an Active Source or Set Stream Path command, so PiTV itself does not request an input switch.

The reported power/input values are the most recent CEC reports and can briefly lag behind the TV. This makes status safe to check while the TV remains off.

### TV power or input switching doesn't work

- Check the HDMI cable and enable HDMI-CEC in TV settings.
- Try `screen status`, `screen change pi` and `screen change sky`.
- Check recent menu errors with `sudo journalctl -u pitv-menu.service --since "15 minutes ago" --no-pager`.
- A soundbar or AV receiver between the Pi and TV can affect CEC behaviour.

### Guest page says Guest Mode is off

This is expected while Guest Mode is disabled. Turn it on from the Home app switch (if installed) or admin page before guests sign in.

### The screen command says the menu FIFO is missing

```bash
sudo systemctl --no-pager --full status pitv-menu.service
sudo journalctl -u pitv-menu.service --since "15 minutes ago" --no-pager
```

If the menu service has failed, its command channel may be missing until the service starts successfully.

## FAQ

### Can I control everything on a Fire TV Stick with HDMI-CEC?

Not with PiTV's current controls. HDMI-CEC can request that the TV changes input and may support some power functions, but input selection doesn't send every remote button to the Fire TV Stick. Sky Q controls are a separate experimental feature.

### Do guests need SSH access?

No. Guests use the guest page in a phone browser. Create their account on the Pi first and enable Guest Mode. Keep the generated NFC link private, because anyone who has it may be able to use it to sign in as that guest.

### What is the emergency code for?

It is the recovery code for PiTV's local keypad lock and full lockdown. A fresh setup defaults to `000000`; older setups may still use `159753`. Both are public defaults, so replace yours with `screen emergency set <six-digit-code>`.

### Can I erase the old SD card now?

Not immediately. First cold-boot the new card more than once and check TV control, the menu, admin login, guest login, Homebridge, and any games or mirroring you use. Then make and verify a private backup of configuration and credentials that exist only on the old card. Keep the old card untouched as a rollback copy until the new one is reliable.

## Moving to a new SD card

The source code can be cloned again, but personal settings, accounts, codes and local Homebridge configuration may exist only on the old card. Before repurposing it, securely back up anything you need, verify the new card after several cold boots, and keep the old card as a rollback until you're satisfied. Never upload private configuration or credentials to the repository.

