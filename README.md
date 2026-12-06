<h1 align="center">Ward</h1>

<p align="center">
  <img src="data/icons/hicolor/scalable/apps/io.github.smiley_mcsmiles.Ward.svg" alt="Ward icon" width="128" height="128">
</p>

<p align="center">
  <a href="https://github.com/Smiley-McSmiles/Ward/releases"><img src="https://img.shields.io/badge/version-1.1.1-blue.svg?style=flat-square" alt="Version 1.1.1"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg?style=flat-square" alt="MIT License"></a>
  <a href="https://python.org"><img src="https://img.shields.io/badge/python-3.11%2B-blue.svg?style=flat-square" alt="Python 3.11+"></a>
  <a href="https://gtk.org"><img src="https://img.shields.io/badge/toolkit-GTK4%20%7C%20Libadwaita-red.svg?style=flat-square" alt="GTK4 Libadwaita"></a>
  <a href="https://xmpp.org"><img src="https://img.shields.io/badge/protocol-XMPP%20%7C%20OMEMO-purple.svg?style=flat-square" alt="XMPP and OMEMO"></a>
  <a href="https://github.com/Smiley-McSmiles/Ward"><img src="https://img.shields.io/badge/calls-Jingle%20%7C%20WebRTC-orange.svg?style=flat-square" alt="Calls: Jingle and WebRTC"></a>
  <a href="https://github.com/Smiley-McSmiles/Ward"><img src="https://img.shields.io/badge/platform-Linux%20%7C%20BSD-lightgrey.svg?style=flat-square" alt="Linux and the BSDs"></a>
</p>

<p align="center"><strong>Private messaging on the open XMPP network, for Linux and the BSDs.</strong></p>

Ward is a modern XMPP (Jabber) client built with GTK 4 and libadwaita. Chats are end-to-end encrypted with PQ
(PQXDH + SPQR) by default (with OMEMO 2 and legacy OMEMO fallback), messages are written in Markdown, and it works with Conversations, Monal, Dino, Gajim and every other
XMPP app, on any server, including your own. It aims to replace Gajim without losing anything Gajim users rely on.

![An encrypted chat in Ward](docs/screenshots/chat.png)

| | |
| --- | --- |
| ![A group with its members panel](docs/screenshots/group.png) | ![Dark style](docs/screenshots/chat-dark.png) |
| ![Bubbles layout](docs/screenshots/bubbles.png) | ![Preferences](docs/screenshots/preferences.png) |

<p align="center"><img src="docs/screenshots/narrow.png" alt="Ward on a phone-sized screen" width="260"></p>

## Features

- **Encrypted by default.** **PQ** (`urn:ward:pq:0` PQXDH with ML-KEM-1024 + X25519 + Ed25519 and Sparse
  Post-Quantum Ratchet via a native Rust backend) is the default primary protocol, falling back cleanly to **OMEMO 2**
  (with Stanza Content Encryption) and legacy **OMEMO** when talking to peers without PQ support — with a pre-quantum
  encryption warning popup when new OMEMO/OMEMO 2 chats or requests start, plus a **Preferred encryption protocol**
  setting in Preferences > Encryption.
  Blind trust before verification or manual trust, fingerprints in the format Conversations and Gajim show, QR codes and
  verification links, new-device banners, a lock and trust state on every message, and trust export to move to a new
  computer. Encrypted groups for members-only rooms.
- **OpenPGP, optional.** XEP-0373/0374 for chats with Gajim's OpenPGP users. Ward shares the GnuPG keyring that
  [GPGMan](https://github.com/Smiley-McSmiles/GPGMan) manages: pick a key you made there, or import a key file
  GPGMan exported.
- **Rich messages.** Markdown rendered into native widgets: code with syntax highlighting, tables, quotes, lists and
  task lists, spoilers, mentions and emoji. Messages from other apps get the standard XMPP styling, so `*this*` still
  means what they meant.
- **Everything a messenger should do.** Replies, reactions, edits with history, delete for everyone, delivery and
  read receipts synced across your devices, typing notifications, drafts, files and images (encrypted when the chat
  is), full-text search, message requests from strangers, blocking and spam reports.
- **Audio and video calls** with Conversations, Dino, Gajim and Ward: all your devices ring and you answer on one,
  with Jingle, ICE and DTLS-SRTP through GStreamer's WebRTC, STUN and TURN from your server, and a line in the
  chat for every call.
- **Groups and channels.** Private groups and public channels with sensible presets, invites, a members panel,
  roles and moderation, group settings, bookmarks with autojoin and public channel search.
- **Note to self**, a chat with your own address that reaches all your devices (account menu > Note to self).
- **Several accounts**, with a colour each, certificate pinning for self-hosted servers, proxies and Tor, and account
  creation right from the app (with the server's form and CAPTCHA) or from an invite link.
- **For server admins and developers.** Native pages for every ad-hoc command your server offers, invite links,
  an XML console and a service discovery browser.
- **Headless mode, MCP server & AI bridge (optional).** Run Ward without GTK (`--headless`), expose OMEMO-encrypted
  XMPP messaging over stdio MCP (`--mcp`) or a local JSON API (`--api`), and bridge chats to AI coding agents (`agy`,
  `opencode`, `claude`, `codex`, `openclaw`, `hermes`) with per-chat isolated workspaces and sandboxed `systemd` units.
- **A good desktop citizen.** Adaptive from phones to wide screens, notifications that update instead of piling up,
  background mode, an unread badge, an optional tray icon, `xmpp:` links from your browser, deep and searchable
  preferences.

## Install

Ward runs on any Linux distribution and on FreeBSD, OpenBSD, NetBSD and DragonFly BSD with **Python 3.11+, GTK 4.12+
and libadwaita 1.4+**. Download from the [releases page](https://github.com/smiley-mcsmiles/ward/releases):

| System | How |
| --- | --- |
| Any Linux with Flatpak | `flatpak install --user ward-1.1.1.flatpak` (everything included) |
| Any Linux from 2024 on (glibc 2.39+) | `chmod +x ward-1.1.1-x86_64.AppImage`, then run it (everything included) |
| Debian 13+, Ubuntu 24.04+, Mint 22+, Pop!_OS | `sudo apt install ./ward_1.1.1_amd64.deb` |
| Fedora 40+, RHEL 10, openSUSE | `sudo dnf install ./ward-1.1.1-1.x86_64.rpm` (`zypper install` on openSUSE) |
| Arch, Manjaro, EndeavourOS | `sudo pacman -U ward-1.1.1-1-x86_64.pkg.tar.xz`, or the PKGBUILD from `recipes.tar.gz` |
| Void | `xbps-install -R . ward` from a `./package.sh void` build, or the template in the recipes |
| Alpine, postmarketOS | the APKBUILD in the recipes (`abuild -r`) |
| Gentoo | the ebuild in the recipes, in a local overlay |
| FreeBSD | the port in the recipes (`net-im/ward`), or `sudo sh install.sh --install-deps` |
| OpenBSD | the port in the recipes (`net/ward`), or `doas sh install.sh --install-deps --vendor` |
| NetBSD | the pkgsrc package in the recipes (`chat/ward`), or `sudo sh install.sh --install-deps --vendor` |
| Anything else | the tarball: `sudo ./install.sh` (or `./install.sh --prefix ~/.local` without root) |

`install.sh` is plain POSIX sh. Run in a terminal, it first lists what this machine is missing and asks whether to
install it: packages with the system's package manager (through sudo or doas when not run as root), then the OMEMO
libraries, legacy OMEMO included, with pip into Ward's own folder. Useful options:

```sh
sudo ./install.sh --yes            # install missing dependencies without asking (--no-legacy-omemo leaves oldmemo out)
./install.sh --no-deps             # don't check or offer to install anything
sudo ./install.sh --install-deps   # dependencies with apt, dnf, zypper, pacman, xbps, apk, emerge, pkg, pkg_add or pkgin
./install.sh --check               # what is missing on this machine, and the command to install it
./install.sh --vendor              # also fetch Python libraries your system has no packages for
sudo ./install.sh --uninstall      # your chats and settings in ~/.config/ward and ~/.local/share/ward stay
```

`ward --check` prints the same report from an installed Ward.

### Encryption libraries

Ward's post-quantum backend (`rust/ward_pq`, compiled into `libward_pq.so`) is built into every release package
(AppImage, Flatpak, `.deb`, `.rpm`, `.pkg.tar.xz`). When installing from the source tarball without a prebuilt library,
`install.sh` compiles it with Cargo/Rust (`rust/ward_pq` vendors its permissive crates inside the release tarball).

The OMEMO libraries ([python-omemo](https://github.com/Syndace/python-omemo), twomemo, oldmemo, x3dh, doubleratchet
and xeddsa) are not in most distributions or in the BSD ports trees yet. The AppImage and the Flatpak include them,
legacy OMEMO included. With the other packages, Ward offers to download them the first time you write an encrypted
message (also under Preferences > Encryption): they go into `~/.local/share/ward/python`, nothing else on your
system changes, and Ward restarts to use them. `install.sh --vendor` does the same for every user of the machine.

Legacy OMEMO (oldmemo), which most apps still use, is licensed under the AGPL-3.0; Ward itself is MIT. The
AppImage and Flatpak include it unmodified; on other installs you can leave it out and talk OMEMO 2 only. See
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for the third-party licenses and source locations.

### Optional extras

GtkSourceView 5 (code highlighting), libspelling (spell check), libsecret (passwords in the system keyring), GnuPG
(OpenPGP), Pillow (smaller images), linkify-it-py (better link detection), the GStreamer media
plugins (video and audio) and GStreamer's WebRTC with libnice (calls; on Fedora `gstreamer1-plugins-bad-free
libnice-gstreamer1 gstreamer1-plugin-gtk4`). `ward --check` lists what you have, and `install.sh` offers to
install them.

Void's GStreamer comes without `webrtcbin` (Void's libnice, 0.1.22, is older than the 0.1.23 GStreamer's WebRTC
plugin needs), so calls are not available there until Void updates libnice; `ward --check` says so. The AppImage
brings its own GStreamer and libnice, so calls work in it on Void.

Calls cross the internet when your server offers STUN and TURN (XEP-0215, as Prosody and ejabberd do with coturn),
or with the servers set in Preferences > Calls; without them they work between devices that can reach each other
directly.

## Running in the background, systemd and runit

Closing the window keeps Ward connected (Preferences > General); **Ctrl+Q** or Quit stops it completely, including
the background part. "Start at login" uses XDG autostart, which works with any init system. If you prefer a
supervised service, both are installed and optional:

```sh
systemctl --user enable --now ward                               # systemd
mkdir -p ~/.config/service && cp -r /usr/share/ward/runit ~/.config/service/ward   # runit (Void, with turnstile)
```

Quitting from the app is respected by both: systemd only restarts Ward after a crash, and under runit Ward marks its
service down before exiting. Nothing in Ward depends on systemd (sleep and resume are noticed through logind or
elogind when either is there).

### Memory

While Ward runs in the background with its window closed, the window is let go after 30 seconds, with everything GTK
and the graphics driver held for it; opening Ward builds it again (Preferences > Advanced > Performance can keep it
instead). Ward also asks GTK for its OpenGL renderer rather than Vulkan, which on many drivers uses several hundred MB
more; Preferences > Advanced > Graphics renderer changes that, and `GSK_RENDERER` or `WARD_RENDERER` in the
environment override it. "Software" leaves the graphics driver out entirely, which roughly halves Ward's memory.

`ward --memory-report`, run while Ward is running, shows where its memory goes (and Gajim's, when it runs too).

## Tray icon

The tray icon (StatusNotifierItem) shows on KDE Plasma, Cinnamon, XFCE, LXQt, MATE, Budgie and on GNOME with the
[AppIndicator extension](https://extensions.gnome.org/extension/615/appindicator-support/). "Automatic" shows it
whenever such a tray is running, and it appears by itself when you turn the extension on later. Clicking it shows or
hides the window; its menu has Show, Preferences and Quit, and it signals unread messages.

## Keyboard

Everything works from the keyboard; **Ctrl+?** or **F1** lists every shortcut.

| Keys | Action |
| --- | --- |
| Ctrl+K | Find a chat or contact |
| Ctrl+N / Ctrl+Shift+N / Ctrl+J / Ctrl+Shift+A | New chat / new group / join a group / add a contact |
| Alt+Up, Alt+Down (Ctrl+Page Up/Down) | Previous / next chat |
| Ctrl+Tab / Ctrl+Shift+Tab | Next / previous chat with unread messages |
| Alt+1 … Alt+9 | Go to chat 1 to 9 |
| Ctrl+F / Ctrl+Shift+F | Search in this chat / search chats |
| Ctrl+R / Ctrl+E (or Up) | Reply to the last message / edit your last message |
| Page Up / Page Down, Ctrl+End | Scroll the messages, jump to the latest |
| Ctrl+L | Write a message |
| Ctrl+U or Ctrl+O | Send a file |
| Ctrl+B / Ctrl+I | Bold / italic |
| Ctrl+Shift+R / Ctrl+Shift+M / Ctrl+Shift+P / Ctrl+Shift+I | Mark read / mute / pin / chat details |
| Escape | Cancel reply or edit, close search, back to the list on small screens |
| Ctrl+Plus / Ctrl+Minus / Ctrl+0 | Text size |
| Ctrl+, / F10 | Preferences / main menu |
| Ctrl+W | Close the window (Ward stays connected in the background) |
| Ctrl+Q | Quit Ward completely |

## OpenPGP and GPGMan

Turn OpenPGP on under Preferences > Encryption. With **Share GPGMan's keyring** on (the default), Ward uses the gpg
program and GnuPG folder you chose in GPGMan, so keys you create or import there show up in Ward's account settings
(Preferences > Accounts > your account > OpenPGP key), and keys Ward creates show up in GPGMan. You can also import an
`.asc` file that GPGMan exported, for your own key or a contact's (contact details > Devices and keys). Passphrases are
asked by gpg-agent, never by Ward.

## Headless Bot Bridge & MCP

Ward can run without GTK as a headless XMPP daemon (`--headless`), expose a stdio MCP server (`--mcp`) and JSON Unix socket API (`--api`), and bridge incoming encrypted (PQ / OMEMO) or plain XMPP chats to local AI coding harnesses (`--bridge`).

- Full setup & multi-harness guide: [`docs/BRIDGE.md`](docs/BRIDGE.md)
- Agent skill instructions (MCP tool usage & guest privacy): [`docs/agent/SKILL.md`](docs/agent/SKILL.md)
- Sample OpenCode agent permissions: [`examples/agents/`](examples/agents/)

### 1. Isolated system user & systemd service (recommended)

Create a dedicated system user (`UID < 1000`, `nologin` shell so it stays hidden from GDM) with its home in `/var/lib/<bot>` so the agent cannot read your personal files:

```sh
sudo useradd -r -m -d /var/lib/gemini -s /usr/sbin/nologin gemini
```

Make sure the harness binary you want to use is installed in a shared path (such as `/usr/local/bin/`), then configure Ward's isolated profile as that user:

```sh
sudo -u gemini -H ward --profile gemini-bot --setup-agent
```

Register Ward's MCP server for your chosen harness (see examples below), then install and start the auto-restarting, filesystem-sandboxed systemd service (`ProtectSystem=strict`, `ProtectHome=read-only`, `ReadWritePaths=` limited to `--workdir` and the bot's own state):

```sh
sudo ward --profile gemini-bot --headless --bridge --systemd --user gemini \
  --harness agy --model hydrogen --workdir /var/lib/gemini/workspaces
```

Each user's chat receives its own `0700` subdirectory inside `--workdir`, and guest MCP sessions are scoped strictly to their own `chat_id`.

### 2. Harness setup examples

Replace `gemini-bot` with your `--profile` name and `gemini` with your service user (or omit `sudo -u gemini -H` to run under your own user with `systemctl --user`).

- **Antigravity CLI (`agy`)**:
  ```sh
  sudo install -m 0755 ~/.local/bin/agy /usr/local/bin/agy
  sudo -u gemini -H agy mcp add ward -- ward --profile gemini-bot --mcp
  sudo -u gemini -H agy   # sign in once, then exit
  sudo ward --profile gemini-bot --headless --bridge --systemd --user gemini \
    --harness agy --model hydrogen --workdir /var/lib/gemini/workspaces
  ```
  Ward runs `agy -p ... --mode auto --dangerously-skip-permissions`.

- **OpenCode (`opencode`)**:
  Add Ward to `/var/lib/opencode/.config/opencode/opencode.json` (with `"permission": {"*": "allow"}` or specific rules):
  ```json
  {
    "mcp": {
      "ward": {
        "type": "local",
        "command": ["ward", "--profile", "opencode-bot", "--mcp"],
        "enabled": true
      }
    },
    "permission": { "*": "allow" }
  }
  ```
  ```sh
  sudo ward --profile opencode-bot --headless --bridge --systemd --user opencode \
    --harness opencode --workdir /var/lib/opencode/workspaces
  ```
  Ward runs `opencode run --auto --session <id>`.

- **Claude Code (`claude`)**:
  ```sh
  sudo -u claude -H claude mcp add --transport stdio ward -- ward --profile claude-bot --mcp
  sudo ward --profile claude-bot --headless --bridge --systemd --user claude \
    --harness claude --workdir /var/lib/claude/workspaces
  ```
  Ward runs `claude -p --dangerously-skip-permissions --resume <id>`.

- **OpenAI Codex CLI (`codex`)**:
  ```sh
  sudo -u codex -H codex mcp add ward -- ward --profile codex-bot --mcp
  sudo ward --profile codex-bot --headless --bridge --systemd --user codex \
    --harness codex --workdir /var/lib/codex/workspaces
  ```
  Ward runs `codex exec --full-auto`.

- **OpenClaw (`openclaw`)**:
  ```sh
  sudo -u openclaw -H openclaw mcp set ward \
    '{"command": "ward", "args": ["--profile", "openclaw-bot", "--mcp"], "transport": "stdio"}'
  sudo ward --profile openclaw-bot --headless --bridge --systemd --user openclaw \
    --harness openclaw --workdir /var/lib/openclaw/workspaces
  ```
  Ward runs `openclaw agent --local --session-id <id> -m ...`.

- **Hermes Agent (`hermes`)**:
  Add Ward to `/var/lib/hermes/.hermes/config.yaml`:
  ```yaml
  mcp_servers:
    ward:
      command: "ward"
      args: ["--profile", "hermes-bot", "--mcp"]
  ```
  ```sh
  sudo ward --profile hermes-bot --headless --bridge --systemd --user hermes \
    --harness hermes --workdir /var/lib/hermes/workspaces
  ```
  Ward runs `hermes chat -q ...`.

### 3. Chat commands

Commands work in a direct chat when typed bare (`model ada`), and anywhere with a `!` prefix (`!model ada`). In a room
only the `!` form counts, so ordinary conversation never triggers a command. A bare command must be the whole message,
so `help me debug this` still goes to the model.

| Command | Who | Action |
| --- | --- | --- |
| `help` | anyone | Markdown menu: the commands for your tier, the active card, and the cards you may pick |
| `status` | anyone | Harness, card, model, thinking mode, whether a turn is running, PQ and OMEMO state |
| `model <card-id>` | anyone | Switch this chat to a persona card. Guests see only the `guest/` folder |
| `model default` | anyone | Load your tier's default card |
| `model <provider/model>` or `model <alias>` | admin | Switch model without a card (no persona applies) |
| `stop` | anyone | Stop the answer in flight |
| `new` / `clear` | anyone | Start a fresh session (`clear` also stops a running turn) |
| `thinking [mode]` | admin | List available thinking modes or set one (e.g. `medium`, `high`, `none`) |
| `harness [name\|list]` | admin | List or switch harness (`agy`, `opencode`, `claude`, `codex`, `openclaw`, `hermes`) |
| `provider [name\|list]` | admin | List or switch provider (`openrouter`, `venice`, `opencode`, `ollama`) |
| `invite <jid> [room]` | admin | Send a contact invite or group chat invite |
| `join <room>` | admin | Join a room |
| `pending` | admin | List contact requests, room invites and tool clearances waiting for a decision |
| `approve [target]` / `deny [target]` | admin | Approve or deny a pending item (`accept`/`decline` also work) |

Persona cards live in `[bridge] cards_dir` (default `<config dir>/models`), laid out as `admin/`, `guest/` and a
root `default.toml`. Each card is one TOML file:

```toml
id = "ada"
name = "Ada (Story)"
base_model_id = "venice/deepseek-v4-1-flash-1017-uncensored"

[params]
system = """
You are Ada...
"""
```

`default.toml` in a tier's folder is the card that tier's chats start with. The active card's `params.system` is
sent with every turn as `[Active model card: <name>]`.

For `ollama/...` cards, `params` can also set `think`, `num_ctx`, `temperature`, `top_p`, `top_k` and the other
sampling options. When the card is selected, Ward writes them into opencode's `~/.config/opencode/opencode.json`
(`providers.ollama.models.<model>`), since opencode reads them from there. That file must be plain JSON, not JSONC.
Cloud cards carry only the persona.

`examples/agents/` has Ward versions of the opencode agent prompts (`ward-admin.md`, `ward-guest.md`, `ward-ops.md`).
They keep opencode's permissions and use Ward's MCP tools (`send_message`, `send_file`) instead of opencode-xmpp's
`[[attach]]` and `[[react]]` markers. To convert opencode-xmpp's JSON cards, run
`tools/cards_to_toml.py SRC_ROOT DST_ROOT`. `[bridge] admin_agent` and `guest_agent` pick the opencode
`--agent` per tier, so guests can run a read-only agent.

## Running from the source

```sh
git clone https://github.com/smiley-mcsmiles/ward && cd ward
python3 -m ward                    # needs the dependencies above
WARD_HOME=/tmp/ward-test python3 -m ward    # a separate profile, for trying things
tools/run-prosody                  # a throwaway local XMPP server with test users
```

Tests: `python3 -m pytest tests` runs the unit tests, the integration tests against a real Prosody (when `prosody` is
installed) and the interface tests (with a display; `xvfb-run -a` works). `ruff check .` and `mypy` must pass too.
`tools/screenshot.py docs/screenshots` renders the screenshots above from demo data.

## Packaging

`./package.sh` builds the tarball, `.deb` and Arch packages on any distribution, `.rpm`, `.xbps`, a FreeBSD `.pkg`,
the Flatpak and the AppImage where their tools are installed, and writes recipes for Alpine, Gentoo, the FreeBSD ports tree, OpenBSD
ports, NetBSD pkgsrc and Flatpak into `dist/recipes/`, with `dist/SHA256SUMS`. See `./package.sh --help`.

`./package.sh appimage` bundles the build machine's Python, PyGObject, GTK, libadwaita and GStreamer (with WebRTC,
libnice, and libav for the videos people send) and the PyPI libraries, OMEMO included, into one file
(`packaging/mkappimage.py`). Build it on Ubuntu 24.04, as CI does: the AppImage runs on systems with that glibc (2.39)
or newer. It needs `patchelf`, `squashfs-tools`, pip and the packages the CI job installs; the AppImage runtime is
downloaded once (or set `APPIMAGE_RUNTIME`). Graphics drivers, X11, ALSA, fonts and glibc stay the system's;
everything else is inside, so the image runs on a system with none of Ward's dependencies. Like every AppImage it
mounts itself with FUSE (`fusermount`); without FUSE, `--appimage-extract-and-run` works.

`./package.sh --version 1.1.0 --all` first sets the version everywhere it is written (the app, README, man page,
metainfo and a new CHANGELOG section to fill in; `tools/set_version.py` does that part on its own). Pre-releases such
as `--version 1.1.0-rc1` work too: each package spells it the way its format sorts before 1.1.0 (`1.1.0~rc1` in the
.deb and .rpm, `1.1.0_rc1` for Alpine and Gentoo, `1.1.0rc1` for Arch, Void and the BSDs).

## Translating

Strings are in `po/ward.pot` (`tools/update-pot.sh` refreshes it). Copy it to `po/<language>.po`, translate, and
`install.sh` compiles it. Hosted translation will open once the strings settle.

## License

MIT, see [LICENSE](LICENSE). The AppImage and Flatpak also include the legacy OMEMO library (oldmemo), which is
AGPL-3.0, and the freedesktop notification sounds, which retain their own licenses. The notices, source locations
and full license texts are in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and [LICENSES/](LICENSES/).

The plan, decisions and what comes next are in [ROADMAP.md](ROADMAP.md).
