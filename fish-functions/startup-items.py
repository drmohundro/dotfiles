#!/usr/bin/env python3
"""Show macOS login items and background items with the binaries/commands behind them.

Reads the Background Task Management database (`sfltool dumpbtm`), the same data
System Settings > General > Login Items uses, and resolves each entry to its
executable, launchd plist, and command line.
"""

import argparse
import json
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

HOME = str(Path.home())
UID = os.getuid()

# BTM type names that show up under "Allow in the Background".
BACKGROUND_TYPES = {"login item", "agent", "daemon", "legacy agent", "legacy daemon", "background tasks"}

FIELD = re.compile(r"^\s*([A-Za-z. ]+?):\s(.*)$")
ITEM = re.compile(r"^\s*#\d+:\s*$")

TTY = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def c(code, text):
    return f"\033[{code}m{text}\033[0m" if TTY else text


def null(v):
    return None if v in (None, "(null)", "") else v


def tidy(path):
    """Swap BTM's /Users/<uid>/ form and $HOME for ~."""
    if not path:
        return path
    path = path.replace(f"/Users/{UID}/", f"{HOME}/")
    return "~" + path[len(HOME):] if path.startswith(HOME + "/") else path


CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "startup-items" / "dumpbtm.txt"


def dump_btm(cached=False):
    """`sfltool dumpbtm` prompts for admin auth (Touch ID) each run, so keep the last dump around."""
    if cached and CACHE.exists():
        return CACHE.read_text()
    try:
        out = subprocess.run(["sfltool", "dumpbtm"], capture_output=True, text=True, check=True).stdout
    except (FileNotFoundError, subprocess.CalledProcessError) as e:
        sys.exit(f"sfltool dumpbtm failed: {e}")
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(out)
    CACHE.chmod(0o600)
    return out


def parse(dump):
    """Return item records from the current user's section and the system (-2) section of the BTM dump."""
    items, cur, mine, embedded = [], None, False, False
    for line in dump.splitlines():
        if "Records for UID" in line:
            mine = re.search(r"Records for UID (-?\d+)", line).group(1) in (str(UID), "-2")
            cur = None
            continue
        if not mine:
            continue
        if ITEM.match(line) and not embedded:
            cur = {}
            items.append(cur)
            continue
        if cur is None:
            continue
        if "Embedded Item Identifiers:" in line:
            embedded = True
            cur["embedded"] = []
            continue
        if embedded:
            m = re.match(r"^\s*#\d+:\s*(\S.*)$", line)
            if m:
                cur["embedded"].append(m.group(1))
                continue
            embedded = False
            if ITEM.match(line):
                cur = {}
                items.append(cur)
                continue
        m = FIELD.match(line)
        if m:
            cur[m.group(1).strip()] = m.group(2).strip()

    records, seen = [], set()
    for it in items:
        key = (it.get("Identifier"), it.get("Type"), it.get("URL"))
        if key in seen:
            continue
        seen.add(key)
        type_ = re.sub(r"\s*\(0x[0-9a-f]+\)$", "", it.get("Type", ""))
        disp = it.get("Disposition", "")
        records.append({
            "name": null(it.get("Name")),
            "developer": null(it.get("Developer Name")),
            "team_id": null(it.get("Team Identifier")),
            "type": type_,
            "enabled": "[enabled" in disp,
            "allowed": "disallowed" not in disp,
            "managed": "managed" in it.get("Flags", ""),
            "identifier": null(it.get("Identifier")),
            "url": null(it.get("URL")),
            "executable": null(it.get("Executable Path")),
            "bundle_id": null(it.get("Bundle Identifier")),
            "parent": null(it.get("Parent Identifier")),
            "last_use": null(it.get("Last Use")),
        })
    return records


def running_executables():
    out = subprocess.run(["ps", "-axww", "-o", "comm="], capture_output=True, text=True).stdout
    return {line.strip() for line in out.splitlines() if line.strip()}


def bundle_executable(app_path):
    try:
        with open(os.path.join(app_path, "Contents/Info.plist"), "rb") as f:
            name = plistlib.load(f).get("CFBundleExecutable")
        return os.path.join(app_path, "Contents/MacOS", name) if name else None
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None


def launchd_command(plist_path):
    """Return (label, argv list) from a launchd plist, or (None, None)."""
    try:
        with open(plist_path, "rb") as f:
            p = plistlib.load(f)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None, None
    args = p.get("ProgramArguments") or ([p["Program"]] if p.get("Program") else None)
    if p.get("BundleProgram") and not args:
        args = [p["BundleProgram"]]
    return p.get("Label"), args


def resolve(rec, by_id):
    """Fill in absolute paths, command line, and parent app for a record."""
    parent = by_id.get(rec["parent"]) if rec["parent"] else None
    base = parent["url"] if parent and parent["type"] == "app" and parent["url"] else None

    def absolute(p):
        if p and not p.startswith("/") and base:
            return os.path.join(base, p)
        return p

    rec["url"] = absolute(rec["url"])
    rec["executable"] = absolute(rec["executable"])
    if rec["url"] and rec["url"].startswith(f"/Users/{UID}/"):
        rec["url"] = HOME + rec["url"][len(f"/Users/{UID}"):]
    if rec["executable"] and rec["executable"].startswith(f"/Users/{UID}/"):
        rec["executable"] = HOME + rec["executable"][len(f"/Users/{UID}"):]

    rec["plist"] = rec["url"] if rec["url"] and rec["url"].endswith(".plist") else None
    rec["command"] = None
    if rec["plist"]:
        label, args = launchd_command(rec["plist"])
        rec["label"] = label
        if args:
            if base and args[0].startswith("Contents/"):
                args = [os.path.join(base, args[0])] + args[1:]
            rec["command"] = args
            if not rec["executable"]:
                rec["executable"] = args[0]
    if not rec["executable"] and rec["url"] and rec["url"].endswith(".app"):
        rec["executable"] = bundle_executable(rec["url"])
    return rec


def owner_name(rec, by_id):
    """The top-level row System Settings groups this item under (app or developer).

    The app/developer record itself is usually "disabled" even when its toggle is on,
    so the per-item disposition is what reflects the Settings toggle."""
    seen = set()
    cur = rec
    while cur.get("parent") and cur["parent"] in by_id and cur["parent"] not in seen:
        seen.add(cur["parent"])
        cur = by_id[cur["parent"]]
    if cur is rec:
        return rec["developer"] or rec["name"] or rec["identifier"] or "?"
    return cur["name"] or cur["identifier"] or "?"


def load(cached=False):
    records = parse(dump_btm(cached))
    by_id = {r["identifier"]: r for r in records if r["identifier"]}
    # Resolve apps first so children can build paths relative to them.
    for r in sorted(records, key=lambda r: r["type"] != "app"):
        resolve(r, by_id)
    procs = running_executables()
    for r in records:
        r["running"] = bool(r["executable"] and r["executable"] in procs)
    return records, by_id


def status(rec):
    on = c("32", "on ") if rec["enabled"] else c("2", "off")
    run = c("32", "● running") if rec["running"] else c("2", "○ stopped")
    return f"{on}  {run}"


def detail(label, value, indent):
    if value:
        print(f"{indent}{c('2', label.ljust(8))} {value}")


def login_items(args):
    records, _ = load(args.cached)
    items = [r for r in records if r["type"] == "app" and (r["enabled"] or args.all)]
    items.sort(key=lambda r: (not r["enabled"], (r["name"] or "").lower()))
    if args.json:
        return print(json.dumps(items, indent=2))
    if not items:
        return print("No login items.")
    for r in items:
        name = c("1", r["name"] or r["identifier"])
        dev = c("2", f"  {r['developer']}") if r["developer"] else ""
        print(f"{status(r)}  {name}{dev}")
        indent = " " * 16
        detail("app", tidy(r["url"]), indent)
        detail("binary", tidy(r["executable"]), indent)
        detail("bundle", r["bundle_id"], indent)
        if args.verbose:
            detail("team", r["team_id"], indent)
            detail("last", r["last_use"], indent)


def background_items(args):
    records, by_id = load(args.cached)
    items = [r for r in records if r["type"] in BACKGROUND_TYPES]
    if not args.all:
        items = [r for r in items if r["enabled"]]
    if args.running:
        items = [r for r in items if r["running"]]
    if args.filter:
        needle = args.filter.lower()
        items = [r for r in items if needle in json.dumps(r).lower() or needle in owner_name(r, by_id).lower()]

    groups = {}
    for r in items:
        r["owner"] = owner_name(r, by_id)
        groups.setdefault(r["owner"], []).append(r)

    if args.json:
        return print(json.dumps(items, indent=2))
    if not groups:
        return print("No background items.")

    for owner in sorted(groups, key=str.lower):
        print(c("1", owner))
        for r in sorted(groups[owner], key=lambda r: (r["type"], r["name"] or "")):
            name = r["name"] or r["identifier"]
            tags = [r["type"]] + (["managed"] if r["managed"] else []) + ([] if r["allowed"] else ["disallowed"])
            print(f"  {status(r)}  {name}  {c('36', ', '.join(tags))}")
            indent = " " * 4
            detail("binary", tidy(r["executable"]), indent)
            if r["command"] and (len(r["command"]) > 1 or r["command"][0] != r["executable"]):
                detail("command", " ".join(tidy(a) for a in r["command"]), indent)
            detail("plist", tidy(r["plist"]), indent)
            if not r["plist"] and r["url"] != r["executable"]:
                detail("path", tidy(r["url"]), indent)
            if args.verbose:
                detail("label", r.get("label") or r["identifier"], indent)
                detail("team", r["team_id"], indent)
                detail("last", r["last_use"], indent)
        print()


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="mode", required=True)

    lp = sub.add_parser("login", help="Open at Login items")
    bp = sub.add_parser("background", help="Allow in the Background items")
    for sp in (lp, bp):
        sp.add_argument("-a", "--all", action="store_true", help="Include disabled items")
        sp.add_argument("-v", "--verbose", action="store_true", help="Show team ID, label, last use")
        sp.add_argument("--json", action="store_true", help="Print JSON")
        sp.add_argument("-c", "--cached", action="store_true", help="Reuse the last BTM dump (skips the auth prompt)")
    bp.add_argument("-r", "--running", action="store_true", help="Only items currently running")
    bp.add_argument("filter", nargs="?", help="Only items matching this text (name, developer, path, ...)")

    args = p.parse_args()
    (login_items if args.mode == "login" else background_items)(args)


if __name__ == "__main__":
    main()
