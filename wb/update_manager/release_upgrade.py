# pylint: disable=duplicate-code
import os
import re
import shutil
import stat
import subprocess
import sys
import textwrap
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .common import (
    CONFIRM_STEPS_ARGNAME,
    LOG_FILENAME_ARGNAME,
    NO_PRELIMINARY_UPDATE_ARGNAME,
    RETCODE_FAULT,
    RETCODE_NO_TARGET,
    RETCODE_OK,
    RETCODE_USER_ABORT,
    UPDATE_DEBIAN_RELEASE_ARGNAME,
    SystemState,
    UserAbortException,
    _cleanup_apt_cached_lists,
    generate_system_config,
    logger,
    release_exists,
    restart_wb_rules,
    run_cmd,
    user_confirm,
)
from .tools import (
    apt_autoremove,
    apt_clean,
    apt_install,
    apt_mark_hold,
    apt_mark_unhold,
    apt_purge,
    apt_update,
    apt_upgrade,
    dpkg_reconfigure,
    systemd_enable,
    systemd_mask,
    systemd_restart,
    systemd_unmask,
)


def _free_space_mb(path):
    fs_stat = os.statvfs(path)
    return fs_stat.f_bavail * fs_stat.f_bsize / 1024 / 1024


def enough_free_space(state: SystemState):
    board = state.target.split("/", maxsplit=1)[0]
    rootfs_is_extended = not os.path.exists("/dev/mmcblk0p6")

    if board in ("wb6", "wb7"):
        min_cache_free_space_mb = 280
        min_system_free_space_mb = 670 if rootfs_is_extended else 350
    elif board == "wb8":
        min_cache_free_space_mb = 310
        min_system_free_space_mb = 750 if rootfs_is_extended else 450
    else:
        raise ValueError(f"Unsupported board: {board}")

    if not rootfs_is_extended:
        if _free_space_mb("/var/cache/apt/archives") < min_cache_free_space_mb:
            logger.error(
                "Need at least %d MB of free space for apt cache (/mnt/data)", min_cache_free_space_mb
            )
            return False

    if _free_space_mb("/usr/bin") < min_system_free_space_mb:
        logger.error("Need at least %d MB of free space in root partition", min_system_free_space_mb)
        return False

    return True


# Debian default root PATH. Perl scripts running in taint mode (e.g. adduser, called from
# maintainer scripts during dist-upgrade) refuse to run any command if a PATH entry is world-writable:
# "Insecure directory in $ENV{PATH} while running with -T switch"
SYSTEM_PATH_DIRS = ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin")


def find_world_writable_dirs(dirs=SYSTEM_PATH_DIRS):
    found = []
    for path in dirs:
        real_path = os.path.realpath(path)
        try:
            mode = os.stat(real_path).st_mode
        except OSError:
            continue
        if mode & stat.S_IWOTH and real_path not in found:
            found.append(real_path)
    return found


def system_dirs_permissions_ok():
    insecure_dirs = find_world_writable_dirs()
    if not insecure_dirs:
        return True

    logger.error(
        "Upgrade stopped: system directories are world-writable: %s\nFix with: chmod o-w %s",
        ", ".join(insecure_dirs),
        " ".join(insecure_dirs),
    )
    return False


TEMP_APT_PREFERENCE_FOR_TOOL = "/etc/apt/preferences.d/001wb-update-tool-bullseye"


def create_temp_apt_policy_for_tool():
    logger.info("Creating temp apt preference to keep wb-update-manager from bullseye")
    with open(TEMP_APT_PREFERENCE_FOR_TOOL, "w", encoding="utf-8") as f:
        f.write(
            textwrap.dedent(
                """
                Package: *wb-update-manager
                Pin: release o=wirenboard,l=*bullseye*
                Pin-Priority: 800

                Package: *wb-update-manager
                Pin: release o=wirenboard,l=*trixie*
                Pin-Priority: 10"""
            ).strip()
        )


def remove_temp_apt_policy_for_tool():
    logger.info("Removing temp apt preference to keep wb-update-manager from bullseye")
    os.remove(TEMP_APT_PREFERENCE_FOR_TOOL)


@contextmanager
def temp_apt_policy_for_tool():
    create_temp_apt_policy_for_tool()
    try:
        yield
    finally:
        remove_temp_apt_policy_for_tool()


def upgrade_and_maybe_switch_tool(assume_yes, log_filename=None):
    user_confirm(
        textwrap.dedent(
            """
            Now the system will be updated using Apt without changing the release.

            It is required to get latest state possible
            to make release change process more controllable.

            Make sure you have all your data backed up."""
        ).strip(),
        assume_yes,
    )

    with temp_apt_policy_for_tool():
        logger.info("Try to install new wb-update-manager version")
        apt_update()
        apt_install("wb-update-manager", assume_yes=assume_yes)

    logger.info("Starting (possibly updated) update utility as new process")
    args = sys.argv + [NO_PRELIMINARY_UPDATE_ARGNAME]

    # preserve update log filename from the first stage
    if log_filename:
        args += [LOG_FILENAME_ARGNAME, log_filename]

    # close log handlers in this instance to make it free for second one
    for handler in logger.handlers:
        handler.close()

    os.execvp(args[0], args)

    logger.fatal("Should not be here after execvp!")
    return 1


TEMP_UPGRADE_SOURCES_LIST = "/etc/apt/sources.list.d/000wb-trixie-upgrade.list"
TEMP_UPGRADE_APT_PREFERENCES = "/etc/apt/preferences.d/000wb-trixie-upgrade"
TEMP_UPGRADE_APT_CONFIG = "/etc/apt/apt.conf.d/000wb-trixie-upgrade"
TEMP_BOOTSTRAP_SOURCES_LIST = "/etc/apt/sources.list.d/000wb-trixie-keyring-bootstrap.list"
MIN_DEBIAN_ARCHIVE_KEYRING_VERSION = "2025.1"

# Package names in the curl pins carry ":any": without it apt pins only the native architecture, and
# on WB8 a foreign-architecture (armhf) libcurl4t64, which is Multi-Arch: same, would be left on
# another version than the native one. wb-configs' own 50backports pins them the same way.
BACKPORTS_CURL_PIN = """

Package: src:curl:any src:ngtcp2:any src:nghttp3:any
Pin: release o=Debian Backports,n=trixie-backports
Pin-Priority: 502"""

# Wiren Board packages (wb-homeui-backend, wb-cloud-agent, wb-mqtt-alice) depend on
# curl (>= 8.15.0), while trixie has 8.14, so the curl binary has to come from trixie-backports
# from the very first stage. Without it apt keeps them back, and on testing the packages that
# Break the old wb-mqtt-homeui are kept back with them; the old wb-mqtt-serial keeps the bullseye
# libcurl4, and through libldap-2.4-2 and libgnutls30 the bullseye libnettle8, which apt 3.0
# Conflicts with. On armhf, where libnettle8 was renamed to libnettle8t64, apt then resolves it
# by removing apt itself (SOFT-7998).
#
# Of curl itself only the OpenSSL flavour is taken from there: libcurl4t64 keeps its name in
# trixie-backports and declares Breaks/Replaces on bullseye libcurl4 itself. The other OpenSSL-flavour
# binaries go with it: trixie libcurl4-openssl-dev depends on exactly its own libcurl4t64 version, so
# left on trixie it would be removed. ngtcp2 and nghttp3 are taken from there as whole sources,
# because trixie-backports libcurl4t64 needs their newer libraries (libngtcp2-16 >= 1.20, trixie has
# 1.11). The GnuTLS flavour of curl must not come from there before the last stage
# (see upgrade_curl_from_backports): trixie-backports libcurl3t64-gnutls is a transitional package
# for libcurl4-gnutls, so the GnuTLS flavour is not pinned here, and libcurl4-gnutls is pinned away
# in case anything else depends on it.
EARLY_BACKPORTS_CURL_PIN = """

Package: curl:any libcurl4t64:any libcurl4-openssl-dev:any libcurl4-doc:any
Pin: release o=Debian Backports,n=trixie-backports
Pin-Priority: 502

Package: src:ngtcp2:any src:nghttp3:any
Pin: release o=Debian Backports,n=trixie-backports
Pin-Priority: 502

Package: libcurl4-gnutls:any
Pin: release o=Debian Backports,n=trixie-backports
Pin-Priority: -1"""

# Wiren Board network-manager is not installable until the last stage (it needs libcurl4-gnutls,
# pinned away until then), and apt does not fall back to the trixie one on its own: it takes
# the highest-priority candidate, finds it unsatisfiable and schedules network-manager for removal
# instead. So it is pinned away until the last stage, where it is installed as a regular upgrade
# over the trixie one (1.52.1-1-wb100 > 1.52.1-1).
WB_NETWORK_MANAGER_PIN = """

Package: src:network-manager
Pin: release o=wirenboard
Pin-Priority: -1"""


def _write_temp_upgrade_sources(filename, trusted=False, backports=False):
    trusted_arg = "[trusted=yes] " if trusted else ""
    logger.info("Creating temp sources list for Trixie on %s", filename)
    sources = textwrap.dedent(
        f"""
        deb {trusted_arg}http://debian-mirror.wirenboard.com/debian trixie main
        deb {trusted_arg}http://debian-mirror.wirenboard.com/debian trixie-updates main
        deb {trusted_arg}http://debian-mirror.wirenboard.com/debian-security trixie-security main"""
    ).strip()

    if backports:
        sources += f"\ndeb {trusted_arg}http://debian-mirror.wirenboard.com/debian trixie-backports main"

    with open(filename, "w", encoding="utf-8") as f:
        f.write(sources)


def create_temp_apt_configs(gnutls_curl_from_backports=False):
    _write_temp_upgrade_sources(TEMP_UPGRADE_SOURCES_LIST, trusted=False, backports=True)

    logger.info("Creating temp apt preferences for Trixie on %s", TEMP_UPGRADE_APT_PREFERENCES)
    preferences = textwrap.dedent(
        """
        Package: *
        Pin: release o=Debian,n=bullseye*
        Pin-Priority: -1

        Package: *
        Pin: release o=Debian,n=trixie
        Pin-Priority: 501

        Package: *
        Pin: release o=Debian,n=trixie-updates
        Pin-Priority: 501

        Package: *
        Pin: release o=Debian,n=trixie-security
        Pin-Priority: 501

        Package: *
        Pin: release o=Debian Backports,n=trixie-backports
        Pin-Priority: 100"""
    ).strip()

    if gnutls_curl_from_backports:
        preferences += BACKPORTS_CURL_PIN
    else:
        preferences += EARLY_BACKPORTS_CURL_PIN + WB_NETWORK_MANAGER_PIN

    with open(TEMP_UPGRADE_APT_PREFERENCES, "w", encoding="utf-8") as f:
        f.write(preferences)

    with open(TEMP_UPGRADE_APT_CONFIG, "w", encoding="utf-8") as f:
        f.write('APT::Key::gpgvcommand "/usr/bin/gpgv";')


def remove_temp_apt_configs():
    logger.info("Cleaning up temp apt configs for trixie transition")
    os.remove(TEMP_UPGRADE_SOURCES_LIST)
    os.remove(TEMP_UPGRADE_APT_PREFERENCES)
    os.remove(TEMP_UPGRADE_APT_CONFIG)


def is_debian_archive_keyring_recent_enough(min_version=MIN_DEBIAN_ARCHIVE_KEYRING_VERSION):
    try:
        query = subprocess.run(
            ["dpkg-query", "--showformat=${Version}", "--show", "debian-archive-keyring"],
            check=True,
            text=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return False

    installed_version = query.stdout.strip()
    if not installed_version:
        return False

    comparison = subprocess.run(
        ["dpkg", "--compare-versions", installed_version, "ge", min_version],
        check=False,
    )
    return comparison.returncode == 0


def upgrade_curl_from_backports(assume_yes):
    # Wiren Board network-manager depends on libcurl4-gnutls (>= 8.20.0-3~), which is available
    # in trixie-backports only, so the GnuTLS curl flavour has to come from there. But the upgrade
    # cannot go from bullseye to trixie-backports curl in one step: bullseye ships libcurl3-gnutls,
    # trixie renamed it to libcurl3t64-gnutls, and trixie-backports (curl 8.21) renamed it once
    # again to libcurl4-gnutls. libcurl4-gnutls declares Breaks/Replaces on libcurl3t64-gnutls
    # only, so nothing tells apt to remove the bullseye libcurl3-gnutls. If it survives until
    # libcurl4-gnutls is unpacked, dpkg refuses to overwrite libcurl-gnutls.so.4 owned by it and
    # the whole dist-upgrade dies (apt-get install -f then retries the very same unpack and dies
    # too).
    #
    # So the GnuTLS curl upgrade is split in two: the earlier stages take it from trixie, where
    # libcurl3t64-gnutls does declare Breaks/Replaces on libcurl3-gnutls and apt removes the
    # bullseye package properly, and this stage takes it from trixie-backports, where
    # libcurl4-gnutls declares them on libcurl3t64-gnutls. Every rename is handled by the
    # metadata of the package doing it, no forced removals needed. The OpenSSL flavour and the
    # curl binary are already taken from trixie-backports on the earlier stages
    # (see EARLY_BACKPORTS_CURL_PIN).
    #
    # Wiren Board network-manager (1.52.1-1-wb100) is newer than the trixie one (1.52.1-1)
    # installed on the first stage, so it is a plain upgrade here, not a downgrade.
    #
    # trixie-backports is in the sources since the first stage, so only the pins change here. The
    # package lists are still refreshed: the previous stages may take long, and trixie-backports
    # curl changes often, so the mirror may have dropped the version the old lists point to.
    logger.info("Taking all of curl from trixie-backports to upgrade Wiren Board network-manager")
    create_temp_apt_configs(gnutls_curl_from_backports=True)
    apt_update()
    apt_upgrade(dist=True, assume_yes=assume_yes)


def bootstrap_debian_archive_keyring(assume_yes):
    if is_debian_archive_keyring_recent_enough():
        logger.info(
            "debian-archive-keyring is already recent enough (>= %s), skipping bootstrap",
            MIN_DEBIAN_ARCHIVE_KEYRING_VERSION,
        )
        return

    logger.info("Bootstrapping debian-archive-keyring from trixie to refresh apt keys")
    _write_temp_upgrade_sources(TEMP_BOOTSTRAP_SOURCES_LIST, trusted=True)

    try:
        apt_update()
        apt_install("debian-archive-keyring", assume_yes=assume_yes)
    finally:
        logger.info("Removing temporary trusted sources list %s", TEMP_BOOTSTRAP_SOURCES_LIST)
        os.remove(TEMP_BOOTSTRAP_SOURCES_LIST)
        _cleanup_apt_cached_lists()


@contextmanager
def make_temp_apt_configs():
    try:
        create_temp_apt_configs()
        yield
    except Exception:
        _cleanup_apt_cached_lists()
        raise
    finally:
        remove_temp_apt_configs()


@contextmanager
def mask_services(*services):
    try:
        logger.info("Masking services %s", str(services))
        systemd_mask(*services)
        yield
    finally:
        logger.info("Unmasking services %s", str(services))
        systemd_unmask(*services)


@contextmanager
def hold_packages(*packages):
    try:
        logger.info("Setting packages %s on hold", str(packages))
        apt_mark_hold(*packages)
        yield
    finally:
        logger.info("Unholding packages %s", str(packages))
        apt_mark_unhold(*packages)


# Matches lines apt-get prints for an unresolvable Breaks, e.g.:
#  libtinfo6 : Breaks: tmux (< 3.3a-4) but 3.1c-1+deb11u1 is to be installed
# Group 1 is the package on the *right* of "Breaks:" (tmux), i.e. the one that
# needs to be upgraded to clear the conflict, not the one declaring the Breaks.
BREAKS_BLOCKED_PACKAGE_RE = re.compile(r"^\s*\S+\s*:\s*Breaks:\s*(\S+)\s*\(", re.MULTILINE)

MAX_BREAKS_RESOLVE_ATTEMPTS = 5


def bootstrap_libc():
    # libc6 is Multi-Arch: same; without an arch qualifier dpkg-query lists every
    # architecture instance (arm64 and armhf on WB8, armhf only on WB6/WB7).
    result = subprocess.run(
        ["dpkg-query", "--showformat=${db:Status-Status} ${Architecture}\n", "--show", "libc6"],
        check=True,
        text=True,
        capture_output=True,
    )
    packages = []
    for line in result.stdout.splitlines():
        status, _, arch = line.partition(" ")
        if status == "installed":
            packages.append("libc6:" + arch)
    if not packages:
        logger.info("libc6 is not installed, skipping libc bootstrap")
        return

    logger.info("Upgrading %s before the dist-upgrade", ", ".join(packages))

    # Upgrade libc6 (all installed architecture variants together, since
    # Multi-Arch: same requires them to have the same version) in its own
    # transaction while apt's normal immediate configuration is still enabled.
    # Otherwise the later Immediate-Configure=0 dist-upgrade can unpack a new
    # library before the matching libc, leaving dpkg unable to run its own tar
    # helper.
    apt_install(*packages, assume_yes=True)


# dist-upgrade only removes packages dropped from Debian by trixie or replaced through
# Conflicts, so dpkg keeps their conffiles, and some of those keep running: e.g. ntp's
# /etc/cron.daily/ntp reads /etc/ntp.conf, which is gone after the switch to ntpsec, so
# cron mails an error every day. Packages already in this state before the upgrade were
# removed by the user, who may want their configs back, so only the ones removed during
# the upgrade are purged. The snapshot is kept on disk because an interrupted upgrade is
# resumed by a new process.
CONFIG_FILES_SNAPSHOT = "/var/lib/wb-debian-release-update-config-files-packages"


def packages_in_config_files_state():
    # ${binary:Package} qualifies Multi-Arch: same packages with their architecture,
    # so only the removed instance gets purged (e.g. libfoo:armhf on WB8)
    result = subprocess.run(
        ["dpkg-query", "--showformat=${db:Status-Status} ${binary:Package}\n", "--show"],
        check=True,
        text=True,
        capture_output=True,
    )
    packages = set()
    for line in result.stdout.splitlines():
        status, _, package = line.partition(" ")
        if status == "config-files":
            packages.add(package)
    return packages


def read_config_files_snapshot():
    with open(CONFIG_FILES_SNAPSHOT, encoding="utf-8") as f:
        return set(f.read().split())


def save_config_files_snapshot():
    if os.path.exists(CONFIG_FILES_SNAPSHOT):
        logger.info("Keeping config-files packages snapshot from the interrupted upgrade")
        return

    packages = packages_in_config_files_state()
    # A truncated snapshot would make every package removed by the user look like
    # removed by the upgrade, so it is written to a temp file and renamed into place
    temp_filename = CONFIG_FILES_SNAPSHOT + ".tmp"
    with open(temp_filename, "w", encoding="utf-8") as f:
        f.writelines(package + "\n" for package in sorted(packages))
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp_filename, CONFIG_FILES_SNAPSHOT)


def discard_unused_config_files_snapshot():
    # The snapshot of a failed upgrade is kept for resuming it, but if the upgrade
    # hasn't removed anything yet and is never resumed, a stale snapshot would make
    # packages removed by the user later on look like removed by the upgrade
    try:
        packages_before = read_config_files_snapshot()
    except FileNotFoundError:
        return

    if packages_in_config_files_state() <= packages_before:
        logger.info("No packages removed by the failed upgrade, discarding config-files packages snapshot")
        os.remove(CONFIG_FILES_SNAPSHOT)


@contextmanager
def config_files_snapshot():
    save_config_files_snapshot()
    try:
        yield
    except BaseException:
        discard_unused_config_files_snapshot()
        raise


def purge_packages_removed_by_upgrade(assume_yes=False):
    try:
        packages_before = read_config_files_snapshot()
    except FileNotFoundError:
        logger.warning("No config-files packages snapshot, not purging packages removed by the upgrade")
        return

    to_purge = sorted(packages_in_config_files_state() - packages_before)
    if to_purge:
        logger.info("Purging leftovers of packages removed by the upgrade: %s", ", ".join(to_purge))
        try:
            apt_purge(*to_purge, assume_yes=assume_yes)
        except (subprocess.CalledProcessError, UserAbortException):
            # The system is already upgraded; failing here would make every resumed
            # upgrade fail at the same purge again
            logger.warning("Packages %s are not purged, purge them manually", ", ".join(to_purge))

    os.remove(CONFIG_FILES_SNAPSHOT)


SERVICES_TO_RE_ENABLE_AFTER_PURGE = ("ntpsec.service",)


def restore_service_aliases():
    for service in SERVICES_TO_RE_ENABLE_AFTER_PURGE:
        _, state = run_cmd("systemctl", "is-enabled", service, log_suffix="systemctl", raise_on_error=False)
        if state.strip() != "enabled":
            continue
        logger.info("Enabling %s again to restore its aliases", service)
        try:
            systemd_enable(service)
        except subprocess.CalledProcessError:
            # The system is already upgraded, like the purge this is not worth failing it
            logger.warning(
                "Aliases of %s are not restored, run 'systemctl enable %s' manually", service, service
            )


def find_breaks_held_back_packages():
    returncode, output = apt_upgrade(dist=True, dry_run=True, raise_on_error=False)
    if returncode == 0:
        return []

    return sorted(set(BREAKS_BLOCKED_PACKAGE_RE.findall(output)))


def resolve_breaks_held_back_packages(blocked_packages, max_attempts=MAX_BREAKS_RESOLVE_ATTEMPTS):
    # A plain "apt-get dist-upgrade" refuses to introduce a package that was
    # renamed between releases (e.g. Debian's t64 64-bit time_t transition, which
    # is how tmux's libevent-core-2.1-7 dependency became libevent-core-2.1-7t64)
    # just to satisfy a Breaks, so it holds the old package back instead and the
    # whole upgrade dies on the resulting unmet dependency. "apt-get install <pkg>"
    # doesn't have that restriction. Which package (if any) is affected depends on
    # what's installed on a given board, so this discovers the name(s) from a
    # simulated dist-upgrade's own error output instead of hardcoding one, and
    # fixes them up before the real upgrade runs.
    for attempt in range(max_attempts):
        if not blocked_packages:
            return

        logger.info(
            "Upgrading %s explicitly to resolve a Debian package-rename Breaks (attempt %d/%d)",
            ", ".join(blocked_packages),
            attempt + 1,
            max_attempts,
        )
        apt_install(*blocked_packages, assume_yes=True)

        blocked_packages = find_breaks_held_back_packages()


def main_upgrade(assume_yes):
    # these services will be masked (preventing restart during update)
    # and then enabled or restarted manually
    services_to_restart = ("nginx.service", "mosquitto.service", "wb-mqtt-mbgate.service")
    services_to_reenable = ("hostapd.service",)
    services_to_mask = ("nginx.service", "mosquitto.service", "hostapd.service", "wb-mqtt-mbgate.service")

    apt_update()

    # replace obsolete jsonrpc package with new one
    run_cmd("dpkg", "--remove", "--force-depends", "python3-json-rpc", env=os.environ.copy())
    apt_install(assume_yes=True, fix_broken=True)

    blocked_packages = find_breaks_held_back_packages()

    if blocked_packages:
        if not assume_yes:
            logger.info(
                "The following packages must be upgraded explicitly before the dist-upgrade: %s",
                ", ".join(blocked_packages),
            )
            user_confirm(assume_yes=False)
        resolve_breaks_held_back_packages(blocked_packages)

    if not assume_yes:
        # Run the regular simulation after resolving any Breaks conflicts so
        # that the second confirmation describes the actual dist-upgrade.
        logger.info("Simulating upgrade")
        apt_upgrade(dist=True, dry_run=True, show_versions=True)
        user_confirm(assume_yes=False)

    with mask_services(*services_to_mask):
        bootstrap_libc()

        logger.info("Performing actual upgrade")

        # Old NetworkManager Breaks new ppp, and by default apt configures each
        # package the moment it's unpacked, which surfaces that Breaks as a hard
        # dpkg error ("dependency problems prevent configuration of ppp") in the
        # middle of the transaction instead of it being resolved by the ordering
        # apt already computed. Deferring configuration (APT::Immediate-Configure=0)
        # is Debian's own documented workaround for exactly this "dependency
        # problems prevent configuration of X" failure on a release upgrade.
        immediate_configure_off = ["APT::Immediate-Configure=0"]
        apt_upgrade(
            dist=True, assume_yes=True, options=immediate_configure_off
        )  # this step is confirmed in simulating above

        logger.info("Performing actual upgrade - second stage (e2fsprogs update)")
        logger.debug("Updating packages list, may be outdated after long update procedure")
        apt_update()
        apt_upgrade(dist=True, assume_yes=assume_yes, options=immediate_configure_off)

        logger.info("Performing actual upgrade - third stage (trixie-backports curl for WB network-manager)")
        upgrade_curl_from_backports(assume_yes)

    logger.info("Enabling services which were possibly disabled during update")
    systemd_enable(*services_to_reenable)

    logger.info("Restaring updated services")
    systemd_restart(*services_to_restart)


def reconfigure_wb_configs():
    logger.info("Reconfiguring new wb-configs to enable its services back")
    dpkg_reconfigure("wb-configs")


def touch_system_update_done_flag():
    logger.debug("Creating a flag for banner message to remind about reboot")
    Path("/run/wb-debian-release-updated").touch()


def update_tool_on_new_system(assume_yes):
    logger.info("Updating wb-update-manager tool")
    apt_update()
    apt_install("wb-update-manager", assume_yes=assume_yes)


def update_release_info():
    apt_update()
    apt_install("wb-release-info", assume_yes=True)


@contextmanager
def apply_new_system_config(current_state, new_state):
    generate_system_config(new_state)
    try:
        yield  # perform update
    except Exception:
        logger.info("Restoring original system state")
        generate_system_config(current_state)

        logger.info("Cleaning up apt cache (to make manual apt calls safe from now)")
        _cleanup_apt_cached_lists()
        raise

    logger.debug("new system config has done well, keeping this config and apt cache")


def make_trixie_target_state(state: SystemState) -> SystemState:
    controller_version = state.target.split("/", maxsplit=1)[0]
    return state._replace(target=controller_version + "/trixie")


def get_global_progress_flag() -> str:
    flag = "/var/lib/wb-debian-release-update-in-progress"

    if not os.path.exists(flag):
        return ""

    with open(flag, encoding="utf-8") as f:
        return f.read().strip()


def set_global_progress_flag(value: str):
    flag = "/var/lib/wb-debian-release-update-in-progress"

    if value:
        with open(flag, "w", encoding="utf-8") as f:
            f.write(value)
    else:
        logger.debug("Removing system release update flag")
        os.remove(flag)


def install_progress_banner():
    logger.info("Copying restart-required motd message from current wb-update-manager version")
    shutil.copy("/usr/share/wb-update-manager/99-wb-debian-release-updated", "/etc/update-motd.d/")


def actual_upgrade(current_state, new_state, assume_yes=False):
    user_confirm(
        textwrap.dedent(
            """
            Now the release will be switched to {}, prefix "{}", target "{}".

            During update, the sources and preferences files will be changed,
            then apt-get dist-upgrade action will start.

            This process is potentially dangerous and may break your software.

            To control process on each step, use this command with {} flag.

            STOP RIGHT THERE IF THIS IS A PRODUCTION SYSTEM!"""
        )
        .format(new_state.suite, new_state.repo_prefix, new_state.target, CONFIRM_STEPS_ARGNAME)
        .strip(),
        assume_yes,
    )

    with config_files_snapshot():
        bootstrap_debian_archive_keyring(assume_yes=True)

        with ExitStack() as stack:
            # these operation order is not important
            stack.enter_context(apply_new_system_config(current_state, new_state))
            stack.enter_context(make_temp_apt_configs())
            stack.enter_context(hold_packages("wb-update-manager", "wb-release-info"))
            main_upgrade(assume_yes)

    reconfigure_wb_configs()
    purge_packages_removed_by_upgrade(assume_yes)
    restore_service_aliases()
    apt_autoremove(assume_yes)

    update_release_info()
    update_tool_on_new_system(assume_yes)

    apt_clean()

    touch_system_update_done_flag()


def upgrade_new_debian_release(  # pylint: disable=too-many-branches
    state: SystemState, log_filename, assume_yes=False, confirm_steps=False, no_preliminary_update=False
):
    try:
        # checked on every run, not only on the first one: the upgrade may have already failed
        # because of this and is being resumed
        if not system_dirs_permissions_ok():
            return RETCODE_FAULT

        progress_state = get_global_progress_flag()
        if not progress_state:
            if not enough_free_space(state):
                return 1
            progress_state = "initialize"

        if not no_preliminary_update:
            if progress_state == "initialize":
                # this may break if apt failed during processes, so should be able to skip it somehow?
                # or enforce tool installation from trixie inside
                set_global_progress_flag("initialize")
                upgrade_and_maybe_switch_tool(assume_yes, log_filename=log_filename)
                return 0  # should never be here

            logger.info('Skipping preliminary upgrade stage due to progress state "%s"', progress_state)

        new_state = make_trixie_target_state(state)
        if not release_exists(new_state):
            logger.error("Target state does not exist: %s", new_state)
            return RETCODE_NO_TARGET

        retcode = RETCODE_OK
        install_progress_banner()

        print("============ Update debian release to trixie ============")
        set_global_progress_flag("progress")

        actual_upgrade(state, new_state, assume_yes=not confirm_steps)

        restart_wb_rules()
        logger.info("Done! Please reboot system")

        set_global_progress_flag(None)

    except UserAbortException:
        logger.info("Aborted by user")
        retcode = RETCODE_USER_ABORT

    except KeyboardInterrupt:
        logger.info("Interrupted by user")
        retcode = RETCODE_USER_ABORT

    except subprocess.CalledProcessError as e:
        logger.error("\nThe subprocess %s has failed with status %d", str(e.cmd), e.returncode)
        retcode = e.returncode

    except Exception:  # pylint: disable=broad-except
        logger.exception("Something went wrong, check output and try again")
        retcode = RETCODE_FAULT

    finally:
        if log_filename:
            logger.info("Update log is saved in %s", log_filename)

    if retcode != RETCODE_OK:
        logger.info("Try running wb-release %s again to continue transition", UPDATE_DEBIAN_RELEASE_ARGNAME)
        set_global_progress_flag("error")

    return retcode
