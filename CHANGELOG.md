# Changelog

## v1.1.6 (2026-12-10)

- **Automatic Attachment Downloads**:
  - Surfaced **Auto-download attachments** under **Preferences → Chats → Media** (`chats.auto_download_mb`, defaulting to **5 MB** with choices from **Never** up to **100 MB**), with per-account overrides and clean handling when an unknown-size attachment exceeds the cap.
- **Notifications & UI Polish**:
  - Added **Minimum time between sounds** (`notify.sound_cooldown`, default **2 s**, `0–60 s`) to avoid simultaneous notification sounds during message bursts.
  - Replaced plain text entries for **Quiet hours** and **Highlight words** with interactive enable/time-picker and add/remove list widgets.
  - Consolidated **Storage** into **General** (8 clean Preferences tabs at `760×660`), masked TURN passwords/secrets with `Adw.PasswordEntryRow`, added master-toggle sensitivity dimming, separated Encryption **Status & Diagnostics** and destructive **Reset keys** actions, formatted device protocol labels cleanly, moved **Re-sync history** into the chat menu, and hid developer tools from the main menu unless `advanced.devtools` is enabled.

## v1.1.5 (2026-12-08)

- **Calling Interop**: Tolerate remote `srflx`/`relay`/`prflx` ICE candidates missing `rel-addr`/`rel-port` in Jingle-to-SDP conversion by supplying standard `raddr`/`rport` fallbacks so calls from older mobile clients connect reliably.

## v1.1.4 (2026-12-07)

- **PQ/OMEMO self-healing & Encryption Diagnostics**: Add automatic PQ/OMEMO session self-healing on decryption failure, a **Repair Ward PQ** action and **Encryption Diagnostics** view in Preferences, and live PEP bundle fetches with random one-time prekey (`opk` / `pqopk`) selection and immediate PEP republishing after prekey consumption.
- **Bridge persona cards, persistence & turn queueing**: Add TOML persona cards (`models/admin/`, `models/guest/`, `default.toml`), Markdown help menu, `provider` / `harness` / `keys [refresh / reset]` chat commands, persistent per-chat bridge state (`bridge_state.json`), serialized per-chat turn queueing (`Queued: N` in `status`), clean process-group `stop` termination, and OpenCode fixes.
- **OMEMO & Devices dialog fixes**: Repair orphaned OMEMO device-list entries on startup/refresh, force live PEP refreshes, fix legacy OMEMO carbons and self-chat requests, and polish Libadwaita device status pills.
- **Self-contained `ward(1)` man page**: Expand `data/ward.1` with complete guides and concrete examples for `--headless`, `--api`, `--mcp` (across `agy`, `opencode`, `claude`, `codex`, `openclaw`, and `hermes`), `--bridge`, `--setup-agent`, sandboxed `--systemd --user` services, TOML persona cards, bridge chat commands, and guest isolation/state paths.

## v1.1.3 (2026-12-05)

- **Native LaTeX math rendering**: Support inline (`$...$`, `\(...\)`) and display (`$$...$$`, `\[...\]`) LaTeX formulas natively without a WebView—including stacked fractions, big operators with limits (`\sum`, `\prod`, `\int`, `\lim`), square roots with overbars, matrices/cases, currency-safe parsing, `Ctrl`+`+`/`-` zoom scaling, and **Save as `.tex`** / **Copy LaTeX** buttons.
- **Interactive Markdown task lists**: Click `- [ ]` / `- [x]` checkboxes directly in messages—outgoing messages sync via XEP-0308 message correction, while received messages persist locally in SQLite.
- **Markdown tables & code block actions**: Zebra-striped tables with **Save as CSV…** and **Copy as CSV** buttons, click-to-copy inline code inside table cells, and code block line numbers with a **Toggle word wrap** button and language-aware **Save as…** button (`.py`, `.sh`, `.kt`, `.rs`, etc.).
- **Saved Messages**: Add a **Saved Messages** shortcut (`+` menu and `Ctrl`+`Shift`+`S`) that opens and pins an encrypted self-chat synced across your devices.
- **Silent & Scheduled Send**: Right-click the Send button or press `Ctrl`+`Shift`+`Enter` for **Send silently** (`<silent xmlns='urn:ward:silent:0'/>`, suppressing recipient notifications) or **Schedule send…**. Scheduled messages appear directly in the chat as clickable bubbles where you can edit text/time, toggle silent delivery, send immediately, or delete.
- **Long-chat scroll stability & recycling**: Add a layout-aware sliding window (`60` items in Bubbles/Cozy, `160` in Compact) to eliminate GTK 4 scroll oscillation, cancel kinetic momentum cleanly at window walls, prewarm ±200 adjacent messages in the background, and recycle plain-text `MessageRow` widgets in place.
- **Unified message context menu & selection**: Claim right-clicks on `MessageRow` in `CAPTURE` phase, parent popovers to `list_overlay` so tall/expandable (>25 line) messages never clip the menu, add **Copy message** below **Copy selection**, and merge consecutive non-code Markdown blocks for continuous drag-selection.
- **Encryption fades & attachment forwarding**: Add smooth 2.5s encryption tint fade-out in Cozy and Compact (IRC) modes for both sent and received messages, lock the quick reaction bar while the emoji picker is open, and forward file attachments as real encrypted uploads instead of raw `aesgcm://` links.

## v1.1.2 (2026-12-04)

Ward 1.1.2 makes **Bubbles** the default message layout, adds customizable encryption-based bubble colors (and matching send button colors) with a smooth fade-out animation for sent messages, eliminates the 1-frame scroll/snap stutter on encrypted message sends, and preserves kinetic scroll momentum in large chats.

### Message Bubble Colors & Default Layout

- Make **Bubbles** (`appearance.layout = "bubbles"`) the default message layout.
- Add configurable encryption bubble colors under **Preferences → Appearance → Colours** (`appearance.bubble_color_plain` defaulting to `#e01b24` Red, `appearance.bubble_color_omemo` defaulting to `#3a944a` Green, and `appearance.bubble_color_pq` defaulting to `#3584e4` Blue) with native `Gtk.ColorDialogButton` color pickers and reset-to-default buttons.
- Keep received bubbles tinted with their encryption color, while newly sent outgoing bubbles start in the encryption color and smoothly fade over 2.5 seconds (`@keyframes bubble-fade-*`) into a neutral Adwaita gray (`alpha(@window_fg_color, 0.09)`).

### Scroll, Animation & Rendering Fixes

- Eliminate the 1-frame scroll jump/stutter when encrypted outgoing messages transition from `Pending` (`🕒`) to `Sent` (`🔒 ✓`) / `Delivered` / `Read`:
  - Include `"encryption"` in `MessageRow._changed()`'s in-place meta update set and apply `.message-meta` on the reserved pending lock icon slot so `ChatService._transmit()` never triggers a full row rebuild or CSS layout resize.
  - Guard `Gtk.ListView.scroll_to()` in `ConversationView.scroll_to_bottom()` via `_scroll_list_to_bottom_if_needed()` so already-bound rows at the bottom do not arm a stale `GtkListBase` scroll anchor.
  - Replace mid-animation `Gtk.Revealer` rebuilds and `opacity: 0` pending states with uninterrupted `msg-enter` keyframe slides and fixed `14x14` `Gtk.Overlay` status icons.
- Preserve kinetic scroll deceleration in long chats by tightening `_on_scrolled()`'s older-history pagination trigger (`adj.get_value() < min(160.0, adj.get_page_size() * 0.2)`).

## v1.1.1 (2026-12-03)

Ward 1.1.1 introduces **PQ** (`urn:ward:pq:0`), Ward's default post-quantum end-to-end encryption protocol powered by a native Rust cryptographic library (`libward_pq.so`), with automatic fallback to OMEMO 2 and legacy OMEMO when peers do not advertise PQ, alongside conversation bottom-snapping and message-entrance animation refinements.

### Post-Quantum Encryption (`urn:ward:pq:0`, PQXDH + SPQR)

- Add `rust/ward_pq` (`libward_pq.so` / `libward_pq.dylib`), an MIT-licensed Rust `cdylib` loaded via pure stdlib `ctypes` (`ward.core.pq.ffi`) using permissive RustCrypto and Dalek crates (ML-KEM-1024, X25519, Ed25519, HKDF-SHA-512, HMAC-SHA-512, AES-256-GCM).
- Implement PQXDH session establishment, Double Ratchet with Sparse Post-Quantum Ratchet (SPQR) ML-KEM-1024 epoch ratcheting, bounded skipped-message-key caching, and XEP-0420 SCE payload wrapping in `ward.core.pq` (`service.py`, `stanzas.py`, `storage.py`, migration `0004_pq.sql`).
- Make **PQ** the primary default encryption protocol (`encryption.protocol = "pq"` in Preferences > Encryption), with automatic secondary fallback to OMEMO 2 and tertiary fallback to legacy OMEMO 0.3 when peers lack PQ devices (and no silent downgrade when a peer advertises PQ devices).
- Add top-menu `PQ` selection, per-chat/contact encryption selectors, `ward --check` / `xmpp:` URI support, `DevicesDialog` trust management, JSON-RPC API / MCP / AI bridge PQ status & pre-quantum request metadata, and a deduplicated pre-quantum encryption warning popup (plus request-list/banner notices) when initiating new OMEMO or OMEMO 2 chats/requests.
- Update `install.sh`, `package.sh`, Flatpak (`org.freedesktop.Sdk.Extension.rust-stable`), AppImage (`ubuntu:24.04` container build), `deb`, `rpm`, Arch, Void, Alpine, Gentoo, and BSD packaging recipes to compile and bundle `libward_pq.so` cleanly offline.

### Interface & Scroll Polish

- Prevent GTK layout/measurement jitter from clearing bottom-stickiness during new-message arrival, keep `scroll_to_bottom()` ordered before `GtkListView::scroll_to` so pending anchors are not cancelled, and unstick promptly on explicit upward wheel scrolls.
- Smooth the `.message-row.animate-enter` CSS keyframe entrance (`24px`, `380ms` cubic-bezier).

## v1.1.0 (2026-11-29)

Ward 1.1.0 adds optional headless, JSON API, stdio MCP server, and AI harness bridge capabilities alongside GUI bubble-wrapping and animation polish.

### Headless Mode, MCP Server & AI Bridge

- Add `--headless`, `--profile`, `--setup-agent`, `--api`, and `--mcp` CLI modes (`ward.headless`, `ward.api`, `ward.mcp`) so Ward's XMPP + OMEMO core runs without GTK and exposes messaging, attachment blocks, invites, and request approvals over a local Unix socket and stdio MCP.
- Add `--bridge` (`ward.bridge`) with adapters for `agy` / `antigravity`, `opencode`, `claude`, `codex`, `openclaw`, and `hermes`, including `--harness`, `--model` (with aliases like `hydrogen`), `--workdir`, XEP-0085 `composing` typing keepalives, and duplicate-reply suppression.
- Add admin/guest access control, `!help`/`!status`/`!harness`/`!model`/`!thinking`/`!invite`/`!accept`/`!deny`/`!new`/`!stop` chat commands, group-chat support, private guest tool-clearance requests, per-chat `0700` isolated workspaces, and guest MCP `chat_id` scoping.
- Add `--systemd` and `--user` to install auto-restarting, filesystem-sandboxed (`ProtectSystem=strict`, `ProtectHome=read-only`, `ReadWritePaths`) systemd services.

### Interface Fixes

- Fix long incoming chat bubbles clipping past the right edge of the window by using a width-constrained vertical wrapper with opposite-side margins in `MessageRow`.
- Replace `Gtk.Revealer` `SLIDE_UP` height-changing row animations with a layout-free CSS keyframe slide-up + fade-in (`@keyframes msg-enter`) so new messages animate smoothly without mid-scroll snapping.

## v1.0.9 (2026-11-29)

- Fix chat image attachments intermittently rendering empty when `texture_async` finishes after `Gtk.Picture` leaves local scope, and fall back to the full image if a thumbnail fails to decode.
- Require `python3-pip` in the RPM spec so fresh Fedora installs always have `pip` available for OMEMO setup, and include `--target` in `ward.extras.check()` verification.
- Scale the chat composer input, placeholder, and sender names (in IRC/compact and list views) with the text zoom shortcuts (`Ctrl++` / `Ctrl+-` / `Ctrl+0`).
- Fix new-message `SLIDE_UP` animation glitching against bottom-snapping by settling scroll position between GTK layout and paint (`PRIORITY_HIGH_IDLE + 15`) and matching the 200 ms reveal duration.
- Float a single shared reaction pill on `ConversationView`'s overlay (via `get-child-position`) centered above the hovered message with a 5 px overlap, keeping single-line text and top-right code-block copy buttons unobstructed.

## v1.0.8 (2026-11-28)

Ward 1.0.8 fixes OMEMO encryption installation on Python 3.14 and 3.15+ (such as Fedora 45) in both `install.sh` and packaged installs (RPM, DEB, Arch) without requiring a C compiler or `libxeddsa` development headers.

- Avoid compiling `xeddsa` from source when PyPI lacks a wheel for the running Python version: `ward.extras` now prefers binary `xeddsa` wheels and automatically falls back to `xeddsa`'s prebuilt `cp313` `abi3` wheel (which bundles `libxeddsa`), while installing all other dependencies natively.
- Update `install.sh` (`vendor()`) to use `ward.extras` so source installs and in-app installs share the same OMEMO installation behavior, and add `python3.15` to `find_python()` and the generated `ward` launcher.

## v1.0.7 (2026-11-24)

Ward 1.0.7 eliminates chat-switching freezes and animation stutter, keeps chats reliably snapped to the bottom on new messages (with a top-of-chat "New message" pill when scrolled up), and significantly reduces memory usage and main-thread work in large chats.

### Scrolling, Animations & New-Message Pill

- Keep the conversation snapped to the bottom when new messages arrive while already at the bottom: commit scroll settling on idle outside `GtkListView::size_allocate`, materialize unbound newest rows, guard programmatic adjustment updates so `_on_upper()` / `_load_older()` never falsely unstick, and re-settle when the 200 ms `SLIDE_UP` message animation finishes.
- Add a top-of-chat **New message** (`N new messages`) overlay pill below the header bar when new messages arrive while scrolled up; clicking it smoothly jumps straight to the newest message at the bottom, and scrolling back down or switching chats clears it automatically.
- Switch chat transitions from `SLIDE_UP` (`220 ms`) to `CROSSFADE` (`120 ms`) so `GtkListView` lays out and scrolls once instead of re-allocating on every frame.
- Stage chat-switch loading with `_open_seq` cancellation, recycle existing `MessageRow` widgets across chat switches instead of tearing down and rebuilding the entire list pool, and defer GStreamer video/audio stream loading (`video.attachment`) to low-priority idle.

### Responsiveness & Rendering

- Decode message image attachments and avatars asynchronously off the main thread (`texture_async()`) with `weakref` and stale-row guards, keeping the GTK frame clock smooth when opening or scrolling chats with pictures.
- Change the default graphics renderer from forced OpenGL (`opengl`) to GTK's choice (`auto`) to prevent `gdk_gl_context_make_current()` context failures from freezing Wayland rendering (OpenGL and Software remain selectable in Preferences).
- Update `MessageRow` selection, highlight, status/meta, reactions, and reply previews in place instead of rebuilding the entire row, reuse hover-bar buttons across row recycles, and cache MIME `Gio.Icon` lookups.
- Debounce in-chat FTS search (`120 ms` + `80 ms`, immediate on Enter) with stale-search cancellation and batched `Adw.ActionRow` reuse.
- Fast-path plain-text paragraphs and table cells in `ward.gui.render`, defer `GtkSource.View` syntax highlighting to low-priority idle, sample longest lines in `_CodeScroller`, and defer `selectable=True` on large tables until hover.
- Coalesce burst sidebar updates, diff-check `ChatRow`/`ContactRow` updates, bound `Composer` completion scans, and reuse a single typing-pause timer.

### Memory & Leak Fixes

- Expand `ward.gui.lifetime.release()` to recurse through `Gtk.Revealer`, `Gtk.Frame`, `Gtk.ScrolledWindow`, `Gtk.Viewport`, `Adw.Clamp`, `Gtk.CenterBox`, `Gtk.Paned`, `Gtk.Stack`, `Gtk.Popover`, and related containers, and track `Gtk.EventController`, `Gtk.Adjustment`, `Gtk.TextBuffer`, and `Gtk.EntryBuffer` handlers so torn-down `MessageRow`s and closed dialogs are collected cleanly.
- Enforce a `48 MiB` byte budget alongside the `200`-entry LRU in the texture cache (`widgets.py`) with bounded negative-lookup caching.
- Bound `MessageList` retention in `Chats` (`MAX_CACHED_LISTS = 12` + `trim_inactive()`), use lazy `MessageItem` containers and `_init_props`, and replace full `ml.items()` copies with indexed `store.get_item()` access.
- Fix cleanup, stale-response guards, and timer cancellation across `EmojiPicker`, `XmlConsole` (`MAX_LINES` pre-slicing), `MembersPanel`, `CallWindow`, `Tray`, and closed dialogs.

### Database, Markup & Core Services

- Add a dedicated read-only SQLite WAL worker (`ward-db-read`) with priority-ordered queues, 7 new partial/composite indexes (`0003_indexes.sql`), row-value pagination, and `UNION ALL` lookup in `find_message_job` so searches and history loads never stall behind writes.
- Use `slots=True` on markup AST nodes, add plain-text fast paths and a bounded thread-safe LRU parse cache (`256` entries / `256 KB`), and cap span depth in XEP-0393 styling.
- Add per-account `flush_outbox` locks, coalesced OMEMO `review` + `executemany`, worker-thread thumbnail prep, batched roster fetches, and MUC `occupant_id`/timer cleanup.

## v1.0.6 (2026-11-19)

Ward 1.0.6 fixes scrolling over code blocks and tables, improves message-list performance, and includes a broad set of security, resource-handling, and widget-lifetime fixes.

### Scrolling & Performance

- Scrolling with the pointer inside a fully expanded code block, or over a table, no longer moves the conversation at double speed on GTK 4.16+; the wheel forwarder is now only installed below GTK 4.16 and matches `GtkScrolledWindow` step size.
- Trim hot paths in the message list, cache `org.gnome.desktop.interface` `Gio.Settings` lookups, and stop message rows from piling up attachment signal handlers.
- Upload files sequentially, play MP3 attachments in the system player, and replace the clicked word on spellcheck suggestions.

### Security & Input Validation

- Validate avatar SHA-1 hashes before building cache paths to prevent path traversal, and write avatar files atomically via `tempfile.mkstemp`.
- Reject CR/LF/whitespace in HTTP proxy `CONNECT` target hosts, enforce SOCKS5 username/password length limits, cap HTTP proxy response header reads, validate `Content-Length` headers (including negative values), and cache `SSLContext` instances.
- Strip `\r` as well as `\n` from HTTP upload `PUT` headers.
- Reject direct Jingle `session-initiate` calls and ignore MUC room invites from blocked contacts.

### Resource, Database & Lifetime Fixes

- Remove duplicate `os.dup()` on the PipeWire fd from `Gio.UnixFDList.get()` in the screen-sharing portal, close portal sessions on failure, and clear timeouts cleanly.
- Clean up temporary upload and re-encoded image files in `try/finally` / `try/except` blocks if validation or copying fails.
- Restore the SQLite transaction (`BEGIN`) after `Database.backup_to()` so subsequent transactions succeed.
- Close sockets reliably across all paths in `probe_certificate()`, preserve the active proxy when probing failed certificates, and handle `ET.ParseError` in account registration streams.
- Guard GTK callbacks, idle/timeout handlers, and `MediaSession` signal connections against dismantled windows, dialogs, composer, message rows, members panel, sidebar, and XML console.

### Messaging, Encryption & Parser Fixes

- Cap quote nesting depth (`_MAX_QUOTE_DEPTH = 32`) and track unmatched inline markers in `ward.core.markup.styling` to prevent deep recursion and quadratic scanning.
- Guard `ChatService.mark_read()` against concurrent reentrancy, track `reply_to_me`, and match groupchat error stanzas properly.
- Ensure message retention cleanup also forgets cached attachment files and removes expired rows from in-memory `MessageList` instances.
- Check MUC room features in `HistoryService.supported()`, refresh missing OpenPGP sender keys before trust evaluation, and surface clearer errors when no other group members have OMEMO keys.

## v1.0.5 (2026-10-26)

Ward 1.0.5 makes deleting mean deleting, downloads the files that used to sit there waiting, keeps a record of stanzas
you did not watch, and fixes calls on servers that offer TURN over TLS.

## Deleting a message

Deleting your own message, or a group moderator deleting someone else's, now removes the image bubble along with the
message and deletes the cached media and thumbnail it had downloaded. Before, the tombstone stayed behind with the
photo still under it, the bytes still on disk.

## Deleting a group

Destroying a group as its owner now removes it locally as well: the sidebar entry, the conversation, the search index
rows and every cached photo and video the group held. The room is gone on the server, so nothing could ever reopen it,
and keeping the row only left an empty group behind.

Clearing a chat's history now also removes the media those messages left in the cache.

## Downloads

Small files from contacts are downloaded automatically, using one size limit per account (1 MB by default) instead of
a limit that only covered files; the old file-only setting is carried over. Files sent by another of your own devices
are downloaded too, and an open chat now shows a file once a background download finishes.

## XML console

The XML console keeps up to 1 MB of recent stanzas per account while its window is closed, so opening it shows what
happened before you looked. Clear, pause and the stanza filter work on that history.

## Calls

XEP-0215 `turns` services are accepted as TURN over TLS on port 5349, which servers such as Prosody advertise instead
of a plain TURN entry. ICE media state changes are written to the call trace, so a call that never connects says where
it stopped.

## Encryption

Key-exchange stanzas carry no payload; when one is addressed to another of your devices Ward no longer reports it as
an empty message it could not decrypt. A migration removes the empty errors earlier versions stored.

## v1.0.4 (2026-10-24)

Ward 1.0.4 makes creating and joining groups clearer, and fixes opening photos and videos in the AppImage on
desktops where GLib's default-app helper lives somewhere else.

## New groups

The New group dialog now suggests the room address from the group name and the server's group-chat service, for
example `blap@conference.example.org`. The advanced address can still be edited by hand.

Instead of typing comma-separated addresses, **Invite contacts** opens a searchable list of roster contacts with
checkboxes. The chosen contacts are invited after the room is created, and the dialog shows who is selected.

## Joining groups

A group-chat service domain such as `conference.example.org` is not a room. Ward now rejects it with a clear message
instead of sending a join presence and reporting “This group is full”. The Join group dialog also treats a bare name
or domain as search text and only joins a full room address such as `room@conference.example.org`.

## AppImage

The AppImage now bundles GLib's `gio-launch-desktop` helper and points `GIO_LAUNCH_DESKTOP` at it. Opening a photo or
video with the desktop's default app therefore works on Cinnamon, Arch and any other system where the bundled GLib
would otherwise look for the helper at a path that does not exist.

## v1.0.3 (2026-10-24)

The encryption menu in a chat is simpler and follows how OMEMO is actually used. **Default (OMEMO)** now means
legacy OMEMO 0.3, the version Conversations, Gajim and Dino use, and **OMEMO 2** is an explicit choice for chats
where every device supports it. **GPG/PGP** stays available when OpenPGP is enabled, and **Off** sends plain
messages. Chats saved with the old "OMEMO (automatic)" or "Legacy OMEMO only" values behave like the new default.

Removing one of your other devices now also deletes its published bundles, not just its entry in the device list.
That matters for clients which treat every bundle item as a device (Ward Android does): they would otherwise keep
encrypting for a removed device, even one that was lost or stolen. The OMEMO 2 bundle item and the legacy
per-device bundle node are both deleted. If deleting the device list fails, the bundle is left alone so other
clients can still reach the device the list says is active.

**Remove inactive devices** now also prunes orphaned OMEMO 2 bundles that older Ward versions left behind. It only
runs against a non-empty device list, so a failed or empty fetch cannot delete every bundle.

Reactions, edits and other body-less updates keep working when a chat uses legacy OMEMO. Since legacy OMEMO can
only carry a text body, they are sent without an OMEMO wrapper, the way Conversations sends them.

## v1.0.2 (2026-10-22)

Encryption keys can now be backed up and restored. Preferences > Encryption > Your devices > Manage has **Export
this device…** and **Import a device…**, which keep this device's OMEMO identity and every session in a
passphrase-protected file. Restoring it on a new install keeps the same device ID and fingerprint, so contacts do not
have to approve a new device after an update, a reinstall or a move to another computer.

OpenPGP keys get **Export public key…** and **Export secret key (backup)…** in an account's settings. The secret-key
file can be protected with the key's own passphrase, and importing it on a fresh account selects it for that account.
Key backups are written readable only by the user (0600), and importing a damaged or incompatible device backup
leaves the keys already on the device untouched.

## v1.0.1 (2026-10-20)

Calls work with Conversations. Ward's calls used a `<jingle-message>` wrapper around the call invitations that no
other app sends or understands, so Conversations never saw Ward's calls and Ward never saw theirs. They are rebuilt
on the standard Jingle Message Initiation (XEP-0353), with the Jingle-to-SDP translation Conversations uses, and are
tested end to end: Opus and VP8 both ways, answering on one of two devices, declining, cancelling, busy. The STUN and
TURN settings (server discovery, manual servers, shared-secret credentials, relay only) and the Preferences test stay.

The session descriptions now carry the ICE candidates gathered so far as well as trickling the rest, Ward advertises
SDP offer/answer (urn:ietf:rfc:3264) so Conversations does the same, and answer content names follow the offer even
when a webrtcbin version renames its mids. GStreamer errors (no microphone, no camera) end a call with a reason
instead of leaving it "Connecting" until the timeout. Audio-only calls make no video sink, so they work on a system
without a display server.

Preferences > Calls > Audio lets you choose the microphone and speaker GStreamer should use, and set their volumes;
a call in progress follows volume changes. STUN and TURN stay empty by default and come from the server's discovery
or from what you enter in Preferences; calls between different networks need one of them. Every call writes a short
trace to ~/.local/state/ward/calls.log, independent of the Debug log setting, including candidate types and the
peer's termination reason.

Video calls can share the desktop: the call window has a Share screen button, using the XDG ScreenCast portal and
PipeWire on Wayland and ximagesrc on X11.  The camera and screen are two branches of the same video track, so
switching needs no renegotiation and the other side keeps seeing the same call.

The AppImage bundles GtkSourceView's language specs and style schemes, so code blocks are highlighted there too.
Scrolling with the pointer over a code block or table reaches the message list on GTK 4.14, the composer's attach,
emoji and send buttons are vertically centered, and Ctrl+W closes the window even where GTK's application
accelerators do not pass through.

An AppImage: one file with Python, GTK, libadwaita, GStreamer's WebRTC with libnice and the OMEMO libraries inside,
for distributions where Ward's dependencies are missing or too old. Calls work in it on Void, whose own GStreamer has
no WebRTC. `./package.sh appimage` builds it; CI builds and starts it. The image includes NSS's crypto modules
(libsoftokn3, libfreebl3, ...): libsrtp2 is built against NSS, which loads them by name, and without them SRTP could
not start, so calls connected but carried no voice. Its own encryption libraries come before an existing
distribution's private folder, whose modules are built for another Python and used to hide the image's.

## v1.0.0 (2026-10-18)

The first release.

- **Encrypted by default:** OMEMO 2 with Stanza Content Encryption and legacy OMEMO side by side, blind trust before
  verification or manual trust, fingerprints in the format other apps use, QR codes and verification links, new
  device banners, per-message lock and trust indicators, trust export and import. Encrypted groups for members-only
  rooms.
- **OpenPGP (optional):** XEP-0373/0374 with the GnuPG keyring that GPGMan uses, key choice per account, key
  generation, and importing keys that GPGMan exported.
- **Messaging:** Markdown with code highlighting, tables, quotes, task lists and spoilers (XEP-0393 styling for
  other apps), replies, reactions, edits with history, delete for everyone, receipts, read markers synced across
  devices, typing notifications, drafts, mentions, message requests and blocking.
- **Groups and channels:** private and public presets, invites, members panel, roles and moderation, room settings,
  bookmarks with autojoin, public channel search, history from the room archive.
- **Files:** HTTP upload with encryption (aesgcm links), thumbnails, metadata stripping, automatic downloads.
- **Accounts:** sign in, create an account (with the server's form and CAPTCHA), invite links, several accounts,
  certificate pinning, proxies and Tor, password change and account deletion.
- **Power tools:** server administration with any ad-hoc command as a native form, account invites, XML console,
  service discovery.
- **Desktop:** adaptive libadwaita interface from phones to wide screens, notifications, background mode, tray icon,
  unread badge, xmpp: links, generated preferences with search.
- **Packages:** install.sh for every Linux distribution and the BSDs, .deb, .rpm, Arch and Void packages, recipes for
  Alpine, Gentoo, FreeBSD, OpenBSD, NetBSD and a Flatpak manifest.
