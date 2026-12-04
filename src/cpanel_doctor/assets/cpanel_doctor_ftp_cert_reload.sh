#!/bin/bash
# cpanel-doctor:ftp-domain-cert
#
# Make ProFTPd load a renewed domain certificate.
#
# The ftp-domain-cert patch points the dedicated-IP vhosts in /etc/proftpd.conf at
# /var/cpanel/ssl/apache_tls/<vhost>/certificates and combined. AutoSSL renews the
# certificate in place under that same path, but ProFTPd reads it only at start
# and on SIGHUP, so without this hook port 21 keeps handing out the old
# certificate until it expires.
#
# Registered by cpanel-doctor on Whostmgr::AutoSSL::installssl and
# Whostmgr::SSL::installssl (post stage).
#
# SIGHUP goes to the ProFTPd master only (systemctl --kill-who=main): it re-reads
# the configuration and certificates for new sessions, while the session children
# keep running, so transfers in progress are not cut.
#
# Coalescing: AutoSSL fires the event once per vhost. The lock is taken
# non-blockingly; an invocation that finds it held exits, because the holder is
# still inside its DEBOUNCE sleep and reloads after this certificate was written.
#
# Managed file: edits are lost on reapply.

DEBOUNCE=20

PROFTPD_CONF=/etc/proftpd.conf
APACHE_TLS=/var/cpanel/ssl/apache_tls/
LOCK=/var/run/cpanel_doctor_ftp_cert_reload.lock
LOG=/var/log/cpanel_doctor_ftp_cert_reload.log

export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/sbin:/usr/bin:/bin${PATH:+:$PATH}

if [ "$1" = "--worker" ]; then
    (
        flock -n 9 || exit 0
        sleep "$DEBOUNCE"
        # Nothing to do unless a vhost actually serves a domain certificate.
        grep -q "$APACHE_TLS" "$PROFTPD_CONF" 2>/dev/null || exit 0
        if systemctl kill --kill-who=main --signal=HUP proftpd >/dev/null 2>&1; then
            how="SIGHUP"
        else
            /usr/local/cpanel/scripts/restartsrv_ftpd >/dev/null 2>&1
            how="restartsrv_ftpd"
        fi
        echo "$(date '+%F %T') proftpd reload ($how, debounce=${DEBOUNCE}s)" >>"$LOG"
    ) 9>"$LOCK"
    exit 0
fi

if command -v setsid >/dev/null 2>&1; then
    setsid "$0" --worker >/dev/null 2>&1 </dev/null &
else
    "$0" --worker >/dev/null 2>&1 </dev/null &
fi

echo "1 ProFTPd reload scheduled"
exit 0
