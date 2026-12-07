# Move an install made under the app's old name (meshcore-influx) to meshcore-collector.
# Sourced by install.sh, which defines say/die and calls migrate_old_name as root after
# the new code and venv are in place. ROOT (default "") prefixes every path, for tests.
#
# Guarantees:
# - Nothing moves while the old service runs: it is stopped first, and the move stops
#   if it is still active.
# - The config and state folders are renamed, never copied, merged or overwritten. If
#   an old folder and its new name both exist, it stops before changing anything.
# - Each step acts only if its old part is still there, so a run that failed part way
#   finishes when run again.
# - The old code folder (code and a venv whose scripts name its path; install.sh has
#   built new ones) is removed only after the config and state have moved.

OLD_NAME=meshcore-influx
NEW_NAME=meshcore-collector

migrate_old_name() {
    local root=${ROOT:-} old=$OLD_NAME new=$NEW_NAME d
    local unit=$root/etc/systemd/system/$old.service
    [[ -e $unit || -e $root/etc/$old || -e $root/var/lib/$old || -e $root/opt/$old ]] || return 0

    for d in etc var/lib; do
        if [[ -e $root/$d/$old && -e $root/$d/$new ]]; then
            die "both $root/$d/$old and $root/$d/$new exist: keep one (as $root/$d/$new), remove the other, then run this again"
        fi
    done

    say "Moving the install from $old to $new"
    if [[ -e $unit ]]; then
        systemctl disable --now "$old.service" >/dev/null 2>&1 || true
    fi
    if systemctl is-active --quiet "$old.service"; then
        die "$old.service is still running; stop it (systemctl stop $old) and run this again"
    fi

    for d in etc var/lib; do
        if [[ -e $root/$d/$old ]]; then
            mv "$root/$d/$old" "$root/$d/$new" || die "could not move $root/$d/$old to $root/$d/$new"
            say "  $root/$d/$old -> $root/$d/$new"
        fi
    done

    # The service user's home was the old state folder.
    if [[ $(getent passwd "${SVC_USER:-meshcore}" | cut -d: -f6) == "/var/lib/$old" ]]; then
        usermod -d "/var/lib/$new" "${SVC_USER:-meshcore}" || die "could not set ${SVC_USER:-meshcore}'s home to /var/lib/$new"
    fi

    if [[ -e $root/opt/$old ]]; then
        rm -rf "$root/opt/$old" || die "could not remove $root/opt/$old"
    fi
    if [[ -e $unit ]]; then
        rm -f "$unit" || die "could not remove $unit"
        systemctl daemon-reload
    fi
    say "  moved; logs from before the move: journalctl -u $old"
}
