"""Command line entry point.

    ward                      open the window (or bring the running one to front)
    ward xmpp:alex@example.org?message
    ward --background         start hidden, stay connected (used by autostart)
    ward --quit               quit the running instance
    ward --check              report libraries and optional features, then exit
    ward --debug              log everything to the terminal
"""

from __future__ import annotations

import argparse
import os
import sys

from . import APP_NAME, __version__


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ward", description="%s, an XMPP client" % APP_NAME)
    p.add_argument("uris", nargs="*", metavar="URI", help="xmpp: links to open")
    p.add_argument("-b", "--background", action="store_true", help="start without a window")
    p.add_argument("-q", "--quit", action="store_true", help="quit the running instance")
    p.add_argument("--check", action="store_true", help="show which libraries and features are available")
    p.add_argument("--memory-report", action="store_true", help="show where the running Ward's memory goes")
    p.add_argument("--profile", default="", metavar="NAME", help="use an isolated profile directory (sets WARD_HOME)")
    p.add_argument("--headless", action="store_true", help="run Ward core + local JSON API without GTK")
    p.add_argument("--bridge", action="store_true", help="enable the AI harness bridge in headless mode")
    p.add_argument("--systemd", action="store_true",
                   help="install and start a systemd --user auto-restarting service for headless bridge mode")
    p.add_argument("--mcp", action="store_true", help="run the stdio MCP server")
    p.add_argument("--api", nargs="+", metavar=("METHOD", "JSON"), help="call the running Ward JSON API")
    p.add_argument("--setup-agent", action="store_true", help="configure an agent XMPP account from the CLI")
    p.add_argument("--jid", default="", help="agent JID for --setup-agent")
    p.add_argument("--password-file", default="", help="password file for --setup-agent")
    p.add_argument("--owner", action="append", default=[], help="owner bare JID for --setup-agent")
    p.add_argument("--harness", default="", help="default harness (e.g. agy, opencode, claude)")
    p.add_argument("--model", default="", help="default model or alias (e.g. hydrogen)")
    p.add_argument("--workdir", default="", metavar="DIR",
                   help="base workspace directory for per-chat isolated agent directories")
    p.add_argument("--user", default="", metavar="USER",
                   help="OS user to run the service/bridge as (locks filesystem access to that user + --workdir)")
    p.add_argument("--debug", action="store_true", help="verbose logging to the terminal")
    p.add_argument("--version", action="version", version="%s v%s" % (APP_NAME, __version__))
    return p


RENDERERS = {"opengl": "gl", "software": "cairo"}


def _choose_renderer() -> None:
    """GTK's renderer, chosen before GTK starts: GSK_RENDERER from the environment wins, then WARD_RENDERER, then the
    preference.  GTK picks Vulkan by default where it can, which on many drivers costs hundreds of MB more than
    OpenGL for an app like this one, so Ward asks for OpenGL unless told otherwise."""
    if os.environ.get("GSK_RENDERER"):
        _software_only(os.environ["GSK_RENDERER"])
        return
    choice = os.environ.get("WARD_RENDERER", "")
    if not choice:
        try:
            from .settings import Settings

            choice = Settings()["advanced.renderer"]
        except Exception:
            choice = "auto"
    renderer = RENDERERS.get(choice, choice if choice not in ("auto", "") else "")
    if renderer:
        os.environ["GSK_RENDERER"] = renderer
        _software_only(renderer)


def _disable_gdk(*flags: str) -> None:
    """Add values to GDK_DISABLE (a comma-separated list).  "all" turns the list into exceptions, so leave that
    alone: the user meant it."""
    old = [v for v in os.environ.get("GDK_DISABLE", "").split(",") if v]
    if "all" in old:
        return
    os.environ["GDK_DISABLE"] = ",".join(old + [f for f in flags if f not in old])


def _software_only(renderer: str) -> None:
    """Keep GDK from setting up graphics backends the chosen renderer does not use: loading the graphics driver
    for them costs 100 MB or more, and time at startup, even when nothing is drawn with it."""
    if renderer == "cairo":
        _disable_gdk("gl", "vulkan")
    elif renderer in ("gl", "ngl"):
        # OpenGL: GDK would still try Vulkan first, and pick it when the driver offers it
        _disable_gdk("vulkan")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    args = _parser().parse_args(argv[1:])
    if args.profile and not os.environ.get("WARD_HOME"):
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
        os.environ["WARD_HOME"] = os.path.join(base, "ward-profiles", args.profile)
    from . import extras, i18n, log, paths

    extras.activate()

    i18n.setup()
    log.setup("verbose" if args.debug else "off", to_file=False if args.debug else None)
    if args.check:
        from . import deps

        print(deps.report())
        return 1 if deps.missing_required() else 0
    if args.memory_report:
        from . import memreport

        return memreport.run()
    if args.systemd:
        from . import headless

        return headless.install_systemd_service(
            profile=args.profile, harness=args.harness, model=args.model,
            workdir=args.workdir, user=args.user, debug=args.debug)
    if args.user and os.geteuid() == 0:
        import pwd
        pw = pwd.getpwnam(args.user)
        os.environ["HOME"] = pw.pw_dir
        os.environ["USER"] = pw.pw_name
        os.setgid(pw.pw_gid)
        os.setuid(pw.pw_uid)
    if args.setup_agent or args.headless or args.mcp or args.api:
        from . import aio, headless
        from .mcp.server import run_mcp

        sock = os.environ.get("WARD_SOCKET") or paths.socket_path(args.profile)
        loop = aio.install()
        if args.setup_agent:
            return loop.run_until_complete(
                headless.run_setup_agent(args.jid, args.password_file, args.owner, args.harness, args.model))
        if args.api:
            method = args.api[0]
            raw = args.api[1] if len(args.api) > 1 else None
            return loop.run_until_complete(headless.run_api_call(sock, method, raw))
        if args.mcp:
            return loop.run_until_complete(run_mcp(sock))
        return loop.run_until_complete(
            headless.run_headless(sock, with_bridge=args.bridge, harness=args.harness,
                                  model=args.model, workdir=args.workdir))
    _choose_renderer()
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gtk  # noqa: F401
    except (ImportError, ValueError) as e:
        from . import deps

        sys.stderr.write("Ward needs GTK 4 and libadwaita with their Python bindings (%s).\n%s\n"
                         % (e, deps.install_hint("gtk", "adw", "gi")))
        return 1
    from . import deps

    missing = deps.missing_required()
    if missing:
        sys.stderr.write("Missing: %s\n%s\n" % (", ".join(f.title for f in missing),
                                                deps.install_hint(*[c for f in missing for c in f.components])))
        return 1
    from . import aio
    from .gui.app import WardApplication

    loop = aio.install()
    app = WardApplication()
    forwarded = [argv[0]] + (["--background"] if args.background else []) + (["--quit"] if args.quit else []) + \
        list(args.uris)
    with loop.running():
        status = app.run(forwarded)
    return status


if __name__ == "__main__":
    sys.exit(main())
