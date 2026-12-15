#!/usr/bin/env python3
"""Build a Debian package from a git checkout and install it on a test machine.

    deploy-deb.py TARGET [--src DIR] [-p PACKAGE ...] [-s SERVICE ...] [--restart] [--lines N]
    deploy-deb.py --self-test [-v]      # run the built-in unit tests

Steps (the script stops at the first one that fails):
  1. Copy the source tree, uncommitted edits included, to a fresh temp dir.
  2. Stamp a dev version there with `gbp dch --snapshot`. Your real
     debian/changelog is never touched. A released 1.0 becomes
     1.0+~<timestamp>.gbp<hash>, which sorts above 1.0 and every earlier dev
     build, and below any later release (1.0.1, 1.1, 1.0+deb12u1).
  3. Build with dpkg-buildpackage. If the source builds more than one .deb and
     you didn't pick with --package, stop and print a ready-to-paste command
     for each package.
  4. Copy the .deb(s) to ~/debs on TARGET with scp.
  5. In ONE `ssh -t` session with ONE sudo: apt-get install them, restart the
     services if --restart, show status and recent logs for each --service,
     and delete the copied .debs whatever happens.

Exit codes: 0 done, 1 a step failed, 2 bad arguments,
3 installed but a --service isn't active, 130 interrupted.

TARGET should be a Host entry in ~/.ssh/config, so your ControlMaster /
ControlPersist settings apply and only sudo asks for a password.
Needs on this machine: git, git-buildpackage, dpkg-dev, the package's build
dependencies and an ssh client. Needs bash on the target (Essential on Debian).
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
import unittest
from pathlib import Path

REMOTE_DIR = "debs"  # on the target, relative to your home directory
REQUIRED_TOOLS = ["git", "gbp", "dpkg-buildpackage", "dpkg-parsechangelog", "ssh", "scp"]
SUDO_PROMPT = "[sudo] password for %u on %H: "
EXIT_SERVICE_DOWN = 3


class StepFailed(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def run(step, cmd, capture=False, show=None, **kwargs):
    """Run one command, echo it first, and stop everything if it fails."""
    print(f"\n==> {step}\n    $ {show or shlex.join(cmd)}", flush=True)
    result = subprocess.run(cmd, text=True, capture_output=capture, **kwargs)
    if result.returncode != 0:
        if capture:
            print(result.stdout + result.stderr, file=sys.stderr)
        raise StepFailed(f"{step} failed (exit code {result.returncode})", result.returncode)
    return result.stdout.strip() if capture else None


def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Build a dev .deb and install it on TARGET over SSH.",
        epilog="Run the built-in unit tests with: %(prog)s --self-test")
    p.add_argument("target", help="SSH host to install on, e.g. a Host from ~/.ssh/config")
    p.add_argument("--src", default=".", type=Path,
                   help="package source directory, containing debian/ (default: current dir)")
    p.add_argument("-p", "--package", action="append", default=[],
                   help="binary package to install when the source builds several; "
                        "repeat for more")
    p.add_argument("-s", "--service", action="append", default=[],
                   help="systemd service to report on afterwards; repeat for several")
    p.add_argument("--restart", action="store_true",
                   help="also restart the --service units after installing "
                        "(not needed if the package's postinst restarts them)")
    p.add_argument("--lines", type=int, default=20,
                   help="log lines to show per service (default: 20)")
    return p.parse_args(argv)


def git_output(repo, *args):
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else ""


def check_prerequisites(src):
    missing = [t for t in REQUIRED_TOOLS if shutil.which(t) is None]
    if missing:
        raise StepFailed("missing tools on this machine: " + ", ".join(missing))
    if not (src / "debian" / "changelog").is_file():
        raise StepFailed(f"{src} has no debian/changelog; point --src at the package")
    top = git_output(src, "rev-parse", "--show-toplevel")
    if not top or Path(top).resolve() != src:
        raise StepFailed(f"{src} must be the top of a git repository (gbp needs that)")


def copy_tree(src, tree):
    """Copy the checkout to `tree` and return the git dir gbp should use there.

    Usually that's the copied .git folder. In a submodule or linked worktree,
    .git is a file pointing at the real git dir, often by a relative path that
    breaks once copied, so use the real git dir. Rewriting the .git file isn't
    enough: a submodule's git dir sets core.worktree back to the original
    folder, so stamp_version also sets GIT_WORK_TREE.
    """
    shutil.copytree(src, tree, symlinks=True)
    if (tree / ".git").is_dir():
        return tree / ".git"
    return Path(git_output(src, "rev-parse", "--absolute-git-dir"))


def changelog_field(tree, field):
    out = subprocess.run(["dpkg-parsechangelog", "-S", field], cwd=tree,
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise StepFailed(f"couldn't read {field} from debian/changelog: {out.stderr.strip()}")
    return out.stdout.strip()


def stamp_version(tree, git_dir, src, stamp):
    """Give the copy a snapshot version and return it.

    The version is newer than every earlier dev build (the stamp is a
    timestamp) and older than the next real release.
    """
    env = dict(os.environ, GIT_DIR=str(git_dir), GIT_WORK_TREE=str(tree),
               GIT_OPTIONAL_LOCKS="0")  # never touch the real repo's index
    # dch refuses to run without a name/email for the changelog entry. This
    # entry is thrown away, so borrow them from git if they aren't set.
    if not (env.get("DEBEMAIL") or env.get("EMAIL")):
        env["DEBEMAIL"] = git_output(src, "config", "user.email") or f"{getpass.getuser()}@localhost"
    if not (env.get("DEBFULLNAME") or env.get("NAME")):
        env["DEBFULLNAME"] = git_output(src, "config", "user.name") or getpass.getuser()

    cmd = ["gbp", "dch", "--snapshot", f"--snapshot-number={stamp}",
           "--ignore-branch", "--spawn-editor=never"]
    if changelog_field(tree, "Distribution") != "UNRELEASED":
        # Left alone, gbp guesses the next version, which depends on the build
        # machine (1.1 on Debian, 1.0ubuntu1 on Ubuntu) and can outrank a real
        # 1.0.1. "<current>+" sorts above the release and below anything newer.
        cmd.append(f"--new-version={changelog_field(tree, 'Version')}+")
    run("Stamping a snapshot version", cmd, cwd=tree, env=env)

    version = changelog_field(tree, "Version")
    if f"~{stamp}." not in version:
        raise StepFailed(f"expected a ~{stamp}. snapshot version, got {version!r}")
    return version


def find_debs(folder):
    debs = sorted(p for p in folder.glob("*.deb") if "-dbgsym_" not in p.name)
    if not debs:
        raise StepFailed("the build produced no .deb files")
    return debs


def deb_name(deb):
    return deb.name.split("_", 1)[0]


def select_debs(debs, wanted, rerun):
    """Pick the .debs to install.

    With several and no --package, stop and print one ready-to-paste command
    per package. `rerun` is the command line as the user typed it.
    """
    by_name = {deb_name(d): d for d in debs}
    if wanted:
        unknown = [w for w in wanted if w not in by_name]
        if unknown:
            raise StepFailed(f"not built by this source: {', '.join(unknown)}. "
                             f"It builds: {', '.join(by_name)}")
        return [by_name[w] for w in wanted]
    if len(debs) == 1:
        return debs
    commands = "\n".join(shlex.join([*rerun, "--package", name]) for name in by_name)
    raise StepFailed(f"this source builds {len(debs)} packages ({', '.join(by_name)}). "
                     f"Run one of these instead:\n\n{commands}\n")


def how_to_call_me():
    """The bare script name if its folder is on PATH, otherwise the path used."""
    me = sys.argv[0]
    folder = os.path.dirname(os.path.abspath(me))
    on_path = [os.path.abspath(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    return os.path.basename(me) if folder in on_path else me


def build(src, workdir):
    """Copy the tree, stamp a snapshot version, build. Returns (version, [debs])."""
    tree = workdir / src.name
    print(f"\n==> Copying {src} to a temporary build directory", flush=True)
    git_dir = copy_tree(src, tree)
    stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    version = stamp_version(tree, git_dir, src, stamp)
    print(f"    version: {version}")
    run("Building", ["dpkg-buildpackage", "-b", "-us", "-uc"], cwd=tree)
    return version, find_debs(workdir)


def remote_command(debs, services, restart, lines):
    """What runs on the target. Returns (command for ssh, readable version).

    The outer script runs as you through `bash -c`, so it works whatever your
    login shell is (fish can't parse POSIX sh). Everything that needs root runs
    inside ONE `sudo bash -c`, so sudo asks once even where it doesn't cache
    passwords.
    """
    files = " ".join(shlex.quote("./" + d.name) for d in debs)
    units = [shlex.quote(s) for s in services]
    as_root = [
        "set -e",
        # apt-get (not dpkg -i) so missing dependencies get pulled in.
        # --no-remove: abort rather than let -y quietly remove other packages.
        # --allow-downgrades: lets a dev build replace a newer release build.
        # Lock::Timeout: wait for unattended-upgrades instead of failing.
        "apt-get install -y --no-remove --allow-downgrades "
        f"-o DPkg::Lock::Timeout=120 {files}",
        "failed=0",
    ]
    if restart:
        # A failed restart is recorded, not fatal, so every status still shows.
        as_root += [f"systemctl restart {u} || failed=1" for u in units]
    for u in units:
        as_root += [
            f"echo; echo '==> Status of '{u}",
            f"systemctl status --no-pager -n {lines} {u} || true",
            f"systemctl is-active --quiet {u} || {{ echo '!! '{u}' is not active'; failed=1; }}",
        ]
    as_root.append(f'[ "$failed" = 0 ] || exit {EXIT_SERVICE_DOWN}')
    root_script = "\n".join(as_root)

    as_you = [
        "set -e",
        f"cd {REMOTE_DIR}",
        f"cleanup() {{ rm -f {files}; }}",
        "trap cleanup EXIT",  # delete the .debs whether or not the install works
    ]
    sudo = f"sudo -p {shlex.quote(SUDO_PROMPT)} bash -c"
    script = "\n".join([*as_you, f"{sudo} {shlex.quote(root_script)}"])
    readable = "\n".join([*as_you, f"{sudo} '", *("    " + c for c in as_root), "'"])
    return "bash -c " + shlex.quote(script), readable


def remove_remote(target, names):
    """Best effort: delete copied .debs after a failure that the remote trap
    may not have covered (a dropped connection, Ctrl-C during scp)."""
    paths = " ".join(shlex.quote(f"{REMOTE_DIR}/{n}") for n in names)
    try:
        subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                        target, f"rm -f -- {paths}"],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        pass


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    args = parse_args(argv)
    if args.restart and not args.service:
        print("--restart needs at least one --service", file=sys.stderr)
        return 2
    src = args.src.resolve()
    copied, installing = [], False
    try:
        check_prerequisites(src)
        with tempfile.TemporaryDirectory(prefix="deploy-deb-") as tmp:
            version, built = build(src, Path(tmp))
            debs = select_debs(built, args.package, [how_to_call_me(), *argv])
            run(f"Creating ~/{REMOTE_DIR} on {args.target}",
                ["ssh", args.target, f"mkdir -p {REMOTE_DIR}"])
            copied = [d.name for d in debs]
            run(f"Copying {len(debs)} package(s) to {args.target}",
                ["scp", "-q", *map(str, debs), f"{args.target}:{REMOTE_DIR}/"])
        command, readable = remote_command(debs, args.service, args.restart, args.lines)
        installing = True
        run(f"Installing on {args.target}", ["ssh", "-t", args.target, command],
            show=f"ssh -t {args.target} bash -c, running:\n"
                 + "\n".join("      " + line for line in readable.splitlines())
                 + "\n    (sudo asks for your password once)")
    except StepFailed as e:
        if installing and e.code == EXIT_SERVICE_DOWN:
            print(f"\n!! {version} is installed on {args.target}, but a service "
                  "isn't active (see the status above)", file=sys.stderr)
            return EXIT_SERVICE_DOWN
        if copied:
            remove_remote(args.target, copied)
        print(f"\n!! Stopped: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if copied:
            remove_remote(args.target, copied)
        print("\n!! Interrupted", file=sys.stderr)
        return 130
    print(f"\n==> Done: {version} is installed on {args.target}")
    return 0


# ---------------------------------------------------------------------------
# Unit tests. Run with:  deploy-deb.py --self-test   (add -v to list them)
# They run on this machine only and never contact a target. Tests that need
# git, gbp or dpkg skip themselves when those are missing.
# ---------------------------------------------------------------------------

def _stub(folder, name, body):
    path = Path(folder) / name
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)


class RemoteCommandTests(unittest.TestCase):
    """Run the generated remote command locally against stub sudo, apt-get
    and systemctl, in a fake home folder."""

    DEB = Path("acme-config_1.0+~20261215120000.gbpabc1234_all.deb")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        (self.home / REMOTE_DIR).mkdir(parents=True)
        self.log = self.tmp / "calls.log"
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        # sudo: log one line per call, drop "-p PROMPT", run the rest.
        _stub(bin_dir, "sudo", 'echo "sudo $3 $4" >> "$LOG"; shift 2; exec "$@"')
        _stub(bin_dir, "apt-get", 'echo "apt-get $*" >> "$LOG"; [ -z "$APT_FAIL" ]')
        _stub(bin_dir, "systemctl", '''echo "systemctl $*" >> "$LOG"
for unit; do :; done
case "$1" in
  restart) case " $RESTART_FAILS " in *" $unit "*) exit 1;; esac ;;
  status) echo "status of $unit" ;;
  is-active) case " $ACTIVE " in *" $unit "*) exit 0;; *) exit 3;; esac ;;
esac''')
        self.env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                        HOME=str(self.home), LOG=str(self.log))

    def run_remote(self, services=(), restart=False, active=(), restart_fails=(),
                   apt_fail=False, shell="sh"):
        """Returns (result, list of stub calls, whether the .deb is left behind)."""
        deb = self.home / REMOTE_DIR / self.DEB.name
        deb.write_text("fake deb")
        self.log.unlink(missing_ok=True)
        command, _ = remote_command([self.DEB], list(services), restart, lines=5)
        env = dict(self.env, ACTIVE=" ".join(active), RESTART_FAILS=" ".join(restart_fails),
                   APT_FAIL="1" if apt_fail else "")
        result = subprocess.run([shell, "-c", command], cwd=self.home, env=env,
                                capture_output=True, text=True)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return result, calls, deb.exists()

    def test_happy_path_installs_reports_and_cleans_up(self):
        result, calls, left = self.run_remote(services=["web"], active=["web"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status of web", result.stdout)
        self.assertFalse(left)

    def test_sudo_is_called_once(self):
        result, calls, _ = self.run_remote(services=["a", "b"], restart=True, active=["a", "b"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sum(c.startswith("sudo ") for c in calls), 1, calls)

    def test_failed_restart_still_shows_every_status(self):
        result, _, left = self.run_remote(services=["bad", "ok"], restart=True,
                                          active=["ok"], restart_fails=["bad"])
        self.assertEqual(result.returncode, EXIT_SERVICE_DOWN, result.stderr)
        self.assertIn("status of bad", result.stdout)
        self.assertIn("status of ok", result.stdout)
        self.assertFalse(left)

    def test_inactive_service_gets_its_own_exit_code(self):
        result, calls, left = self.run_remote(services=["web"])
        self.assertEqual(result.returncode, EXIT_SERVICE_DOWN, result.stderr)
        self.assertTrue(any(c.startswith("apt-get install") for c in calls))
        self.assertFalse(left)

    def test_failed_install_cleans_up_and_skips_services(self):
        result, calls, left = self.run_remote(services=["web"], active=["web"], apt_fail=True)
        self.assertNotIn(result.returncode, (0, EXIT_SERVICE_DOWN))
        self.assertFalse(left)
        self.assertFalse(any(c.startswith("systemctl") for c in calls), calls)

    def test_apt_waits_for_the_dpkg_lock(self):
        _, calls, _ = self.run_remote()
        apt = [c for c in calls if c.startswith("apt-get")]
        self.assertIn("DPkg::Lock::Timeout=120", apt[0])

    def test_odd_service_names_are_not_run_as_commands(self):
        self.run_remote(services=["web; touch pwned"])
        self.assertFalse((self.home / "pwned").exists())
        self.assertFalse((self.home / REMOTE_DIR / "pwned").exists())

    def test_command_is_a_single_bash_invocation(self):
        command, _ = remote_command([self.DEB], ["web"], True, 5)
        words = shlex.split(command)
        self.assertEqual(words[:2], ["bash", "-c"])
        self.assertEqual(len(words), 3)

    def test_works_from_other_login_shells(self):
        tried = []
        for shell in ("sh", "dash", "zsh", "fish"):
            if shutil.which(shell) is None:
                continue
            with self.subTest(shell=shell):
                result, _, left = self.run_remote(services=["web"], active=["web"], shell=shell)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(left)
            tried.append(shell)
        self.assertIn("sh", tried)


class SelectDebsTests(unittest.TestCase):
    RERUN = ["deploy-deb.py", "testvm", "-s", "nginx"]
    DB = Path("acme-db-config_1.0_all.deb")
    WEB = Path("acme-web-config_1.0_all.deb")

    def suggested_commands(self, debs, rerun):
        with self.assertRaises(StepFailed) as caught:
            select_debs(debs, [], rerun)
        return [line for line in str(caught.exception).splitlines()
                if line.startswith(rerun[0] + " ")]

    def test_single_deb_needs_no_flag(self):
        self.assertEqual(select_debs([self.WEB], [], self.RERUN), [self.WEB])

    def test_several_debs_stop_with_ready_to_paste_commands(self):
        self.assertEqual(self.suggested_commands([self.DB, self.WEB], self.RERUN), [
            "deploy-deb.py testvm -s nginx --package acme-db-config",
            "deploy-deb.py testvm -s nginx --package acme-web-config",
        ])

    def test_suggested_commands_keep_odd_arguments_quoted(self):
        lines = self.suggested_commands([self.DB, self.WEB], ["deploy-deb.py", "test vm"])
        self.assertEqual(shlex.split(lines[0]),
                         ["deploy-deb.py", "test vm", "--package", "acme-db-config"])

    def test_package_flag_picks_one(self):
        self.assertEqual(select_debs([self.DB, self.WEB], ["acme-web-config"], self.RERUN),
                         [self.WEB])

    def test_unknown_package_is_an_error(self):
        with self.assertRaises(StepFailed):
            select_debs([self.WEB], ["acme-db-config"], self.RERUN)

    def test_debug_symbol_packages_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("acme_1_amd64.deb", "acme-dbgsym_1_amd64.deb"):
                (Path(tmp) / name).touch()
            self.assertEqual([d.name for d in find_debs(Path(tmp))], ["acme_1_amd64.deb"])


def _git(*args, cwd=None):
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "-c", "protocol.file.allow=always", *args],
                   cwd=cwd, check=True, capture_output=True)


def _make_package(folder, version, distribution):
    (folder / "debian").mkdir(parents=True)
    (folder / "debian" / "changelog").write_text(
        f"acme ({version}) {distribution}; urgency=medium\n\n  * Test.\n\n"
        " -- Test <test@example.com>  Mon, 14 Dec 2026 12:00:00 -0500\n")
    _git("init", "-q", "-b", "main", cwd=folder)
    _git("add", "-A", cwd=folder)
    _git("commit", "-qm", "init", cwd=folder)


def _sorts(a, op, b):
    return subprocess.run(["dpkg", "--compare-versions", a, op, b]).returncode == 0


class GitCopyTests(unittest.TestCase):
    def setUp(self):
        if shutil.which("git") is None:
            self.skipTest("needs git")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_copied_submodule_uses_the_copy_not_the_original(self):
        _make_package(self.tmp / "pkg", "1.0", "unstable")
        (self.tmp / "super").mkdir()
        _git("init", "-q", "-b", "main", cwd=self.tmp / "super")
        _git("submodule", "add", "-q", str(self.tmp / "pkg"), "pkg", cwd=self.tmp / "super")
        src = self.tmp / "super" / "pkg"
        tree = self.tmp / "build" / "pkg"
        git_dir = copy_tree(src, tree)
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=tree, text=True,
                             capture_output=True,
                             env=dict(os.environ, GIT_DIR=str(git_dir), GIT_WORK_TREE=str(tree)))
        self.assertEqual(top.returncode, 0, top.stderr)
        self.assertEqual(Path(top.stdout.strip()), tree)

    def test_plain_repo_uses_its_copied_git_dir(self):
        _make_package(self.tmp / "pkg", "1.0", "unstable")
        tree = self.tmp / "build" / "pkg"
        self.assertEqual(copy_tree(self.tmp / "pkg", tree), tree / ".git")


class SnapshotVersionTests(unittest.TestCase):
    STAMP = "20261215120000"

    def setUp(self):
        missing = [t for t in ("git", "gbp", "dpkg", "dpkg-parsechangelog") if shutil.which(t) is None]
        if missing:
            self.skipTest("needs " + ", ".join(missing))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def stamped(self, version, distribution, stamp=STAMP, name="pkg"):
        src = self.tmp / name
        _make_package(src, version, distribution)
        tree = self.tmp / "build" / name
        return stamp_version(tree, copy_tree(src, tree), src, stamp)

    def test_released_version_sorts_between_release_and_next_releases(self):
        v = self.stamped("1.0", "unstable")
        self.assertIn(f"~{self.STAMP}.", v)
        self.assertTrue(_sorts(v, "gt", "1.0"), v)
        for later in ("1.0.1", "1.1", "1.0+deb12u1"):
            self.assertTrue(_sorts(v, "lt", later), f"{v} should sort below {later}")

    def test_non_native_released_version(self):
        v = self.stamped("1.0-1", "unstable")
        self.assertTrue(_sorts(v, "gt", "1.0-1"), v)
        self.assertTrue(_sorts(v, "lt", "1.0-2"), v)

    def test_unreleased_version_sorts_below_that_version(self):
        v = self.stamped("1.1", "UNRELEASED")
        self.assertTrue(_sorts(v, "lt", "1.1"), v)
        self.assertTrue(_sorts(v, "gt", "1.0"), v)

    def test_later_build_is_newer(self):
        first = self.stamped("1.0", "unstable", stamp="20261215120000", name="a")
        second = self.stamped("1.0", "unstable", stamp="20261215120001", name="b")
        self.assertTrue(_sorts(second, "gt", first), f"{second} vs {first}")

    def test_real_changelog_is_untouched(self):
        src = self.tmp / "pkg"
        _make_package(src, "1.0", "unstable")
        before = (src / "debian" / "changelog").read_text()
        tree = self.tmp / "build" / "pkg"
        stamp_version(tree, copy_tree(src, tree), src, self.STAMP)
        self.assertEqual((src / "debian" / "changelog").read_text(), before)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--self-test"]:
        unittest.main(argv=[sys.argv[0], *sys.argv[2:]])
    sys.exit(main())
