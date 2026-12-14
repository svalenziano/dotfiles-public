#!/usr/bin/env python3
"""Build a Debian package from a git checkout and install it on a test machine.

    deploy-deb.py TARGET [--src DIR] [-s SERVICE ...] [--restart] [--lines N]

Steps (the script stops at the first one that fails):
  1. Copy the source tree, uncommitted edits included, to a fresh temp dir.
  2. Stamp a dev version there with `gbp dch --snapshot`.
     Your real debian/changelog is never touched.
  3. Build the .deb(s) with dpkg-buildpackage.
  4. Copy them to ~/debs on TARGET with scp.
  5. In ONE `ssh -t` session: sudo apt-get install them, delete them, then
     show status and recent logs for each --service. sudo asks for your
     password once.

TARGET should be a Host entry in ~/.ssh/config, so your ControlMaster /
ControlPersist settings apply and only sudo asks for a password.
Needs on this machine: git, git-buildpackage, dpkg-dev, the package's
build dependencies, and an ssh client.
"""
import argparse
import datetime
import getpass
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REMOTE_DIR = "debs"  # on the target, relative to your home directory
REQUIRED_TOOLS = ["git", "gbp", "dpkg-buildpackage", "dpkg-parsechangelog", "ssh", "scp"]


class StepFailed(Exception):
    pass


def run(step, cmd, capture=False, show=None, **kwargs):
    """Run one command, echo it first, and stop everything if it fails."""
    print(f"\n==> {step}\n    $ {show or shlex.join(cmd)}", flush=True)
    result = subprocess.run(cmd, text=True, capture_output=capture, **kwargs)
    if result.returncode != 0:
        if capture:
            print(result.stdout + result.stderr, file=sys.stderr)
        raise StepFailed(f"{step} failed (exit code {result.returncode})")
    return result.stdout.strip() if capture else None


def parse_args():
    p = argparse.ArgumentParser(
        description="Build a dev .deb and install it on TARGET over SSH.")
    p.add_argument("target", help="SSH host to install on, e.g. a Host from ~/.ssh/config")
    p.add_argument("--src", default=".", type=Path,
                   help="package source directory, containing debian/ (default: current dir)")
    p.add_argument("-s", "--service", action="append", default=[],
                   help="systemd service to report on afterwards; repeat for several")
    p.add_argument("--restart", action="store_true",
                   help="also restart the --service units after installing "
                        "(not needed if the package's postinst restarts them)")
    p.add_argument("--lines", type=int, default=20,
                   help="log lines to show per service (default: 20)")
    return p.parse_args()


def check_prerequisites(src):
    missing = [t for t in REQUIRED_TOOLS if shutil.which(t) is None]
    if missing:
        raise StepFailed("missing tools on this machine: " + ", ".join(missing))
    if not (src / "debian" / "changelog").is_file():
        raise StepFailed(f"{src} has no debian/changelog; point --src at the package")
    top = subprocess.run(["git", "-C", str(src), "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True)
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != src:
        raise StepFailed(f"{src} must be the top of a git repository (gbp needs that)")


def git_config(key, repo):
    out = subprocess.run(["git", "-C", str(repo), "config", key],
                         capture_output=True, text=True)
    return out.stdout.strip()


def build(src, workdir):
    """Copy the tree, stamp a snapshot version, build. Returns (version, [debs])."""
    tree = workdir / src.name
    print(f"\n==> Copying {src} to a temporary build directory", flush=True)
    shutil.copytree(src, tree, symlinks=True)

    # dch refuses to run without a name/email for the changelog entry. This
    # entry is thrown away, so borrow them from git if they aren't set.
    env = dict(os.environ)
    if not (env.get("DEBEMAIL") or env.get("EMAIL")):
        env["DEBEMAIL"] = git_config("user.email", src) or f"{getpass.getuser()}@localhost"
    if not (env.get("DEBFULLNAME") or env.get("NAME")):
        env["DEBFULLNAME"] = git_config("user.name", src) or getpass.getuser()

    # A timestamp as the snapshot number makes every build newer than the last,
    # even when you haven't committed. gbp adds the commit hash after it.
    stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    run("Stamping a snapshot version",
        ["gbp", "dch", "--snapshot", f"--snapshot-number={stamp}",
         "--ignore-branch", "--spawn-editor=never"], cwd=tree, env=env)
    version = run("Reading the new version",
                  ["dpkg-parsechangelog", "-S", "Version"], capture=True, cwd=tree)
    if "~" not in version:
        raise StepFailed(f"expected a ~ snapshot version, got {version!r}")
    print(f"    version: {version}")

    run("Building", ["dpkg-buildpackage", "-b", "-us", "-uc"], cwd=tree)
    debs = sorted(p for p in workdir.glob("*.deb") if "-dbgsym_" not in p.name)
    if not debs:
        raise StepFailed("the build produced no .deb files")
    return version, debs


def remote_script(debs, services, restart, lines):
    """Shell commands that run on the target inside one `ssh -t` session."""
    files = " ".join(shlex.quote("./" + d.name) for d in debs)
    sudo = "sudo -p '[sudo] password for %u on %H: '"
    cmds = [
        "set -e",
        f"cd {REMOTE_DIR}",
        f"cleanup() {{ rm -f {files}; }}",
        "trap cleanup EXIT",  # delete the .debs whether or not the install works
        # apt-get (not dpkg -i) so missing dependencies get pulled in.
        # --no-remove: abort rather than let -y quietly remove other packages.
        # --allow-downgrades: lets a dev build replace a newer release build.
        f"{sudo} apt-get install -y --no-remove --allow-downgrades {files}",
    ]
    if restart:
        cmds += [f"sudo systemctl restart {shlex.quote(s)}" for s in services]
    cmds.append("failed=0")
    for svc in map(shlex.quote, services):
        cmds += [
            f"echo; echo '==> Status of '{svc}",
            f"sudo systemctl status --no-pager -n {lines} {svc} || true",
            f"systemctl is-active --quiet {svc} || {{ echo '!! '{svc}' is not active'; failed=1; }}",
        ]
    cmds.append('exit "$failed"')
    return "\n".join(cmds)


def main():
    args = parse_args()
    if args.restart and not args.service:
        print("--restart needs at least one --service", file=sys.stderr)
        return 2
    src = args.src.resolve()
    try:
        check_prerequisites(src)
        with tempfile.TemporaryDirectory(prefix="deploy-deb-") as tmp:
            version, debs = build(src, Path(tmp))
            run(f"Creating ~/{REMOTE_DIR} on {args.target}",
                ["ssh", args.target, f"mkdir -p {REMOTE_DIR}"])
            run(f"Copying {len(debs)} package(s) to {args.target}",
                ["scp", "-q", *map(str, debs), f"{args.target}:{REMOTE_DIR}/"])
        script = remote_script(debs, args.service, args.restart, args.lines)
        run(f"Installing on {args.target}",
            ["ssh", "-t", args.target, script],
            show=f"ssh -t {args.target} <<these commands>>\n"
                 + "\n".join("      " + line for line in script.splitlines())
                 + "\n    (sudo asks for your password once)")
    except StepFailed as e:
        print(f"\n!! Stopped: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n!! Interrupted", file=sys.stderr)
        return 130
    print(f"\n==> Done: {version} is installed on {args.target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
