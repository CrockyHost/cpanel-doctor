"""Patch: FTP over TLS presents the server hostname certificate on ftp.<domain>.

Problem
-------
For every account with a dedicated IP, cPanel writes an IP-based virtual host
into ``/etc/proftpd.conf`` (``bin/build_ftp_conf``, ``add_missing_vhosts``)::

    <VirtualHost 5.135.209.164>
      ServerName ftp.example.ro
      ...
      <IfModule mod_tls.c>
          TLSEngine on
          TLSRSACertificateFile /etc/ftpd-rsa.pem
          TLSRSACertificateKeyFile /etc/ftpd-rsa-key.pem

The vhost is named after the domain, but its TLS block points at the FTP
*service* certificate, which is issued for the server hostname. The domain
already owns a valid certificate (AutoSSL issues ``*.example.ro`` there, or one
that names ``ftp.example.ro``), yet FTPS on port 21 hands out the hostname one::

    $ openssl s_client -starttls ftp -connect ftp.example.ro:21
    subject=CN = <server-hostname>

FileZilla, WinSCP and every other client that checks the name warn about an
untrusted certificate on each connection, while the website, cPanel and the mail
ports of the same domain all present the right one.

Fix
---
Point each such vhost's TLS block at the certificate cPanel already keeps for the
domain's web vhost::

    TLSRSACertificateFile    /var/cpanel/ssl/apache_tls/<vhost>/certificates
    TLSRSACertificateKeyFile /var/cpanel/ssl/apache_tls/<vhost>/combined
    TLSCertificateChainFile  /var/cpanel/ssl/apache_tls/<vhost>/certificates

``certificates`` holds the leaf and its chain, ``combined`` the key followed by
the same certificates. ProFTPd sends only the leaf from ``TLSRSACertificateFile``,
so the chain directive is what makes clients able to verify it. A vhost is only
rewritten when that certificate is CA-issued and names ``ftp.<domain>`` or
``<domain>``; anything else keeps cPanel's default.

The certificate is renewed in place under the same path, but ProFTPd reads it
only at start and on SIGHUP. A hook on ``Whostmgr::AutoSSL::installssl`` and
``Whostmgr::SSL::installssl`` therefore sends SIGHUP to the ProFTPd master
(never to the session children, so transfers in progress continue), coalescing an
AutoSSL burst into one reload like ``lsws-ssl-reload`` does.

``build_ftp_conf`` keeps these edits: it only adds a TLS block to a vhost that has
none. A vhost that cPanel recreates (IP change, account restore) comes back with
the default paths, so the patch reads DRIFTED and ``reapply`` heals it.

Shared IPs are not covered: there ProFTPd can only tell domains apart through SNI
and name-based vhosts, which cPanel does not generate.

Components
----------
1. ``hook_script``    the ProFTPd reload script, installed on disk
2. ``hook_autossl``   Whostmgr::AutoSSL::installssl (post) registration
3. ``hook_manual``    Whostmgr::SSL::installssl (post) registration
4. ``vhost_certs``    every eligible dedicated-IP vhost serves its domain's certificate
"""
from __future__ import annotations

import os
import re
import shlex
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

from ..core import Component, Patch, Runner, RunnerError, asset_text
from .lsws_ssl_reload import _parse_registered_events
from .mail_sni_sync import _cert_names, _is_ca_signed, _name_covered, _sni_candidate_domains

PROFTPD_CONF = "/etc/proftpd.conf"
PROFTPD_BIN = "/usr/sbin/proftpd"
CPANEL_CONFIG = "/var/cpanel/cpanel.config"
APACHE_TLS_DIR = "/var/cpanel/ssl/apache_tls"
MANAGE_HOOKS = "/usr/local/cpanel/bin/manage_hooks"
RESTARTSRV_FTPD = "/usr/local/cpanel/scripts/restartsrv_ftpd"
SYSTEMD_UNIT = "proftpd"

ASSET = "cpanel_doctor_ftp_cert_reload.sh"
HOOK_PATH = "/usr/local/cpanel/scripts/cpanel_doctor_ftp_cert_reload.sh"
MARKER = "cpanel-doctor:ftp-domain-cert"

AUTOSSL_EVENT = "AutoSSL::installssl"
MANUAL_EVENT = "SSL::installssl"

# What cPanel writes into a vhost (bin/build_ftp_conf: $_TLS_CERT_PATH and
# $_TLS_KEY_PATH); `remove` puts these back.
DEFAULT_CERT = "/etc/ftpd-rsa.pem"
DEFAULT_KEY = "/etc/ftpd-rsa-key.pem"

CERT_DIRECTIVE = "TLSRSACertificateFile"
KEY_DIRECTIVE = "TLSRSACertificateKeyFile"
CHAIN_DIRECTIVE = "TLSCertificateChainFile"

_VHOST_OPEN_RE = re.compile(r"^\s*<\s*VirtualHost\s+([^>\s]+)[^>]*>", re.IGNORECASE)
_VHOST_CLOSE_RE = re.compile(r"^\s*<\s*/\s*VirtualHost\s*>", re.IGNORECASE)
_TLS_OPEN_RE = re.compile(r"^\s*<\s*IfModule\s+mod_tls\.c\s*>", re.IGNORECASE)
_IFMODULE_CLOSE_RE = re.compile(r"^\s*<\s*/\s*IfModule\s*>", re.IGNORECASE)
_SERVERNAME_RE = re.compile(r'^\s*ServerName\s+"?([^"\s]+)"?', re.IGNORECASE)
_DIRECTIVE_RE = re.compile(r"^(\s*)(\S+)(\s+)(\S+)")


class _VHost(NamedTuple):
    ip: str
    server_name: str              # lower-cased, "" if the vhost has none
    tls_start: int                # line index of <IfModule mod_tls.c>, -1 if absent
    tls_end: int                  # line index of its </IfModule>
    tls: Dict[str, Tuple[int, str]]   # lower-cased directive -> (line index, value)


class _Paths(NamedTuple):
    cert: str
    key: str
    chain: str


def _parse_vhosts(lines: List[str]) -> List[_VHost]:
    """Every ``<VirtualHost>`` of a proftpd.conf, with its mod_tls block."""
    vhosts: List[_VHost] = []
    ip = ""
    in_vhost = False
    server_name = ""
    tls_start = tls_end = -1
    in_tls = False
    tls: Dict[str, Tuple[int, str]] = {}
    for idx, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        if not in_vhost:
            m = _VHOST_OPEN_RE.match(line)
            if m:
                in_vhost, ip = True, m.group(1)
                server_name, tls_start, tls_end, in_tls, tls = "", -1, -1, False, {}
            continue
        if _VHOST_CLOSE_RE.match(line):
            vhosts.append(_VHost(ip, server_name, tls_start, tls_end, tls))
            in_vhost = False
            continue
        if in_tls:
            if _IFMODULE_CLOSE_RE.match(line):
                in_tls, tls_end = False, idx
                continue
            m = _DIRECTIVE_RE.match(line)
            if m:
                tls[m.group(2).lower()] = (idx, m.group(4))
            continue
        if tls_start < 0 and _TLS_OPEN_RE.match(line):
            in_tls, tls_start = True, idx
            continue
        m = _SERVERNAME_RE.match(line)
        if m and not server_name:
            server_name = m.group(1).lower()
    return vhosts


def _ftp_domain(server_name: str) -> str:
    """``ftp.example.ro`` -> ``example.ro``; any other name -> ``""``."""
    if server_name.startswith("ftp.") and server_name.count(".") >= 2:
        return server_name[4:]
    return ""


def _domain_vhost(r: Runner, domain: str) -> str:
    """The web vhost cPanel files ``domain``'s certificate under."""
    cand = _sni_candidate_domains(r).get(domain)
    return cand.vhost if cand else domain


def _desired_paths(r: Runner, vh: _VHost) -> Optional[_Paths]:
    """The domain certificate ``vh`` should serve, or None to leave it alone."""
    domain = _ftp_domain(vh.server_name)
    if not domain or vh.tls_start < 0:
        return None
    if CERT_DIRECTIVE.lower() not in vh.tls or KEY_DIRECTIVE.lower() not in vh.tls:
        return None   # not the block cPanel writes; leave it to build_ftp_conf
    base = os.path.join(APACHE_TLS_DIR, _domain_vhost(r, domain))
    certs = os.path.join(base, "certificates")
    combined = os.path.join(base, "combined")
    if not (r.exists(certs) and r.exists(combined)):
        return None
    if not _is_ca_signed(r, certs):
        return None   # self-signed placeholder: no better than the hostname cert
    names = _cert_names(r, certs)
    if not (_name_covered(vh.server_name, names) or _name_covered(domain, names)):
        return None   # the certificate does not name it; it would fail anyway
    return _Paths(certs, combined, certs)


def _current_paths(vh: _VHost) -> _Paths:
    def val(directive: str) -> str:
        return vh.tls.get(directive.lower(), (-1, ""))[1]
    return _Paths(val(CERT_DIRECTIVE), val(KEY_DIRECTIVE), val(CHAIN_DIRECTIVE))


def _read_conf(r: Runner) -> List[str]:
    return (r.read(PROFTPD_CONF) or "").splitlines(keepends=True)


def _wrong_vhosts(r: Runner) -> List[Tuple[_VHost, _Paths]]:
    """Eligible vhosts that do not serve their domain's certificate yet."""
    out: List[Tuple[_VHost, _Paths]] = []
    for vh in _parse_vhosts(_read_conf(r)):
        want = _desired_paths(r, vh)
        if want is not None and _current_paths(vh) != want:
            out.append((vh, want))
    return out


def _managed_vhosts(r: Runner) -> List[_VHost]:
    """Vhosts whose TLS block this patch pointed at a domain certificate."""
    prefix = APACHE_TLS_DIR.rstrip("/") + "/"
    return [
        vh for vh in _parse_vhosts(_read_conf(r))
        if _current_paths(vh).cert.startswith(prefix)
    ]


def _set_directive(lines: List[str], vh: _VHost, directive: str, value: Optional[str],
                   after: Optional[int]) -> int:
    """Set (or with ``value=None`` delete) ``directive`` in ``vh``'s TLS block.

    Returns how many lines were inserted (+1), deleted (-1) or 0, so the caller
    can shift the indices of later vhosts.
    """
    hit = vh.tls.get(directive.lower())
    if hit is not None:
        idx = hit[0]
        if value is None:
            del lines[idx]
            return -1
        m = _DIRECTIVE_RE.match(lines[idx])
        indent = m.group(1) if m else "      "
        eol = "\n" if lines[idx].endswith("\n") else ""
        lines[idx] = f"{indent}{directive} {value}{eol}"
        return 0
    if value is None:
        return 0
    anchor = after if after is not None else vh.tls_start
    m = _DIRECTIVE_RE.match(lines[anchor]) if anchor != vh.tls_start else None
    indent = m.group(1) if m else "      "
    lines.insert(anchor + 1, f"{indent}{directive} {value}\n")
    return 1


def _rewrite(text_lines: List[str], targets: List[Tuple[_VHost, _Paths]],
             restore: bool = False) -> str:
    """Apply ``targets`` (vhost -> paths) to a copy of the config and return it.

    Vhosts are edited bottom-up so an inserted or deleted line never moves an
    index that is still to be used.
    """
    lines = list(text_lines)
    for vh, paths in sorted(targets, key=lambda t: t[0].tls_start, reverse=True):
        key_idx = vh.tls.get(KEY_DIRECTIVE.lower(), (None, ""))[0]
        # Cert and key are replaced in place (no index moves); the chain line is
        # the only one inserted or deleted, so it goes last.
        _set_directive(lines, vh, CERT_DIRECTIVE, paths.cert, None)
        _set_directive(lines, vh, KEY_DIRECTIVE, paths.key, None)
        _set_directive(lines, vh, CHAIN_DIRECTIVE, None if restore else paths.chain, key_idx)
    return "".join(lines)


def _ftp_server(r: Runner) -> str:
    text = r.read(CPANEL_CONFIG) or ""
    m = re.search(r"^ftpserver=(\S+)", text, re.MULTILINE)
    return m.group(1).strip().lower() if m else ""


def _registered_events(r: Runner) -> Set[str]:
    if not r.exists(MANAGE_HOOKS):
        return set()
    return _parse_registered_events(r.capture([MANAGE_HOOKS, "list"]).stdout or "", HOOK_PATH)


def _hook_desc(event: str) -> List[str]:
    return ["--category", "Whostmgr", "--event", event, "--stage", "post"]


def _reload_proftpd(r: Runner) -> None:
    """Make ProFTPd re-read its config and certificates.

    SIGHUP to the master only: the session children keep running, so transfers
    in progress are not cut. If systemd does not know the unit, fall back to
    cPanel's restart script.
    """
    action = r.run(
        ["systemctl", "kill", "--kill-who=main", "--signal=HUP", SYSTEMD_UNIT],
        check=False,
    )
    if not action.ok and r.exists(RESTARTSRV_FTPD):
        r.run([RESTARTSRV_FTPD], check=False, timeout=180)


def _config_ok(r: Runner) -> Tuple[bool, str]:
    binary = PROFTPD_BIN if r.exists(PROFTPD_BIN) else "proftpd"
    res = r.capture([binary, "-t", "-c", PROFTPD_CONF], timeout=60)
    out = ((res.stdout or "") + (res.stderr or "")).strip()
    return res.returncode == 0, out


def _write_conf(r: Runner, original: str, new: str) -> None:
    """Write the config, test it with ``proftpd -t`` and roll back on failure."""
    try:
        mode = os.stat(PROFTPD_CONF).st_mode & 0o777
    except OSError:
        mode = 0o600
    r.backup(PROFTPD_CONF, suffix=".cpanel-doctor.orig")
    r.write(PROFTPD_CONF, new, mode=mode)
    if r.dry_run:
        return
    ok, out = _config_ok(r)
    if not ok:
        r.write(PROFTPD_CONF, original, mode=mode)
        raise RunnerError(f"proftpd -t rejected the edited config; restored it.\n{out[-800:]}")


def _served_fingerprint(ip: str, server_name: str) -> str:
    """SHA-256 fingerprint of the certificate ProFTPd hands out on ip:21."""
    cmd = (
        f"timeout 10 openssl s_client -starttls ftp -connect {shlex.quote(ip)}:21 "
        f"-servername {shlex.quote(server_name)} </dev/null 2>/dev/null"
        " | openssl x509 -noout -fingerprint -sha256 2>/dev/null"
    )
    res = Runner.capture(["/bin/sh", "-c", cmd], timeout=20)
    return (res.stdout or "").strip().split("=", 1)[-1].upper()


def _file_fingerprint(path: str) -> str:
    res = Runner.capture(["openssl", "x509", "-in", path, "-noout", "-fingerprint", "-sha256"])
    return (res.stdout or "").strip().split("=", 1)[-1].upper()


class FtpDomainCertPatch(Patch):
    id = "ftp-domain-cert"
    name = "FTPS presents the server hostname certificate on ftp.<domain>"
    summary = (
        "Point the dedicated-IP ProFTPd vhosts at their domain's own certificate, so "
        "FTP clients stop warning about the hostname certificate on ftp.<domain>."
    )
    description = (
        "cPanel gives every dedicated-IP account a ProFTPd <VirtualHost> named ftp.<domain>, "
        "but its TLS block points at the FTP service certificate (/etc/ftpd-rsa.pem), which "
        "is issued for the server hostname. FTPS on port 21 therefore presents the hostname "
        "certificate, and FileZilla, WinSCP and other clients warn on every connection, even "
        "though the domain owns a valid certificate (AutoSSL issues *.<domain>) that the "
        "site, cPanel and the mail ports already serve. This patch points each such vhost at "
        "/var/cpanel/ssl/apache_tls/<vhost>/certificates (leaf and chain) and combined (key), "
        "when that certificate is CA-issued and names ftp.<domain> or <domain>, checks the "
        "result with 'proftpd -t' (rolling back on failure) and sends SIGHUP to the ProFTPd "
        "master. Hooks on Whostmgr::AutoSSL::installssl and Whostmgr::SSL::installssl repeat "
        "the SIGHUP after a renewal, coalesced into one reload per AutoSSL run. "
        "build_ftp_conf keeps the edit; a vhost cPanel recreates reads as DRIFTED and is "
        "healed by reapply."
    )
    caveats = (
        "Edits /etc/proftpd.conf, a file cPanel manages (a one-time copy is kept as "
        "proftpd.conf.cpanel-doctor.orig). Only dedicated-IP vhosts are covered: on a shared "
        "IP ProFTPd cannot tell domains apart without SNI vhosts cPanel does not generate, so "
        "those domains keep the hostname certificate. A vhost recreated by cPanel (IP change, "
        "restore) serves the hostname certificate again until the next reapply. Reloading "
        "uses SIGHUP on the master process, so sessions in progress are not interrupted."
    )

    # -- applicability ------------------------------------------------------
    def applicable(self, r: Runner) -> Tuple[bool, str]:
        if not r.exists(MANAGE_HOOKS):
            return False, "manage_hooks not found (not a cPanel host?)"
        server = _ftp_server(r)
        if server and server != "proftpd":
            return False, f"FTP server is {server}, not ProFTPd"
        if not r.exists(PROFTPD_CONF):
            return False, "/etc/proftpd.conf not found (ProFTPd not in use?)"
        if not any(_ftp_domain(vh.server_name) for vh in _parse_vhosts(_read_conf(r))):
            return False, "no dedicated-IP FTP vhosts (shared-IP domains are not covered)"
        return True, ""

    # -- components ---------------------------------------------------------
    def components(self) -> List[Component]:
        return [
            Component(
                "hook_script",
                "ProFTPd reload script run after a certificate is installed",
                self._script_present,
                self._script_apply,
                self._script_remove,
            ),
            Component(
                "hook_autossl",
                f"Whostmgr::{AUTOSSL_EVENT} (post) hook registered with manage_hooks",
                lambda r: AUTOSSL_EVENT in _registered_events(r),
                lambda r: self._reg_apply(r, AUTOSSL_EVENT),
                lambda r: self._reg_remove(r, AUTOSSL_EVENT),
            ),
            Component(
                "hook_manual",
                f"Whostmgr::{MANUAL_EVENT} (post) hook registered with manage_hooks",
                lambda r: MANUAL_EVENT in _registered_events(r),
                lambda r: self._reg_apply(r, MANUAL_EVENT),
                lambda r: self._reg_remove(r, MANUAL_EVENT),
            ),
            Component(
                "vhost_certs",
                "dedicated-IP FTP vhosts serve their domain's own certificate",
                self._certs_present,
                self._certs_apply,
                self._certs_remove,
            ),
        ]

    # hook_script ------------------------------------------------------------
    def _script_present(self, r: Runner) -> bool:
        return MARKER in (r.read(HOOK_PATH) or "")

    def _script_apply(self, r: Runner) -> None:
        r.write(HOOK_PATH, asset_text(ASSET), mode=0o700)

    def _script_remove(self, r: Runner) -> None:
        r.remove(HOOK_PATH)

    # hook registrations -----------------------------------------------------
    def _reg_apply(self, r: Runner, event: str) -> None:
        r.run([MANAGE_HOOKS, "add", "script", HOOK_PATH, "--manual", *_hook_desc(event)],
              check=False)

    def _reg_remove(self, r: Runner, event: str) -> None:
        r.run([MANAGE_HOOKS, "delete", "script", HOOK_PATH, "--manual", *_hook_desc(event)],
              check=False)

    # vhost_certs ------------------------------------------------------------
    def _certs_present(self, r: Runner) -> bool:
        return not _wrong_vhosts(r)

    def _certs_apply(self, r: Runner) -> None:
        wrong = _wrong_vhosts(r)
        if not wrong:
            return
        lines = _read_conf(r)
        original = "".join(lines)
        for vh, paths in wrong:
            r.note(f"vhost_certs: {vh.server_name} ({vh.ip}) -> {os.path.dirname(paths.cert)}")
        _write_conf(r, original, _rewrite(lines, wrong))
        _reload_proftpd(r)

    def _certs_remove(self, r: Runner) -> None:
        managed = _managed_vhosts(r)
        if not managed:
            r.note("vhost_certs: no vhost points at a domain certificate")
            return
        lines = _read_conf(r)
        original = "".join(lines)
        defaults = _Paths(DEFAULT_CERT, DEFAULT_KEY, "")
        _write_conf(r, original, _rewrite(lines, [(vh, defaults) for vh in managed],
                                          restore=True))
        _reload_proftpd(r)

    # -- functional self-test ----------------------------------------------
    def self_test(self, r: Runner) -> Tuple[bool, str]:
        """Check what port 21 actually hands out for every managed vhost."""
        applicable, why = self.applicable(r)
        if not applicable:
            return True, f"not applicable: {why}"
        wrong = _wrong_vhosts(r)
        if wrong:
            names = ", ".join(vh.server_name for vh, _ in wrong[:5])
            return False, f"{len(wrong)} vhost(s) still on the hostname certificate: {names}"
        managed = _managed_vhosts(r)
        if not managed:
            return True, "no dedicated-IP vhost has a certificate that names it"
        stale: List[str] = []
        for vh in managed:
            served = _served_fingerprint(vh.ip, vh.server_name)
            on_disk = _file_fingerprint(_current_paths(vh).cert)
            if not served or served != on_disk:
                stale.append(vh.server_name)
        if stale:
            return False, (
                "ProFTPd is not serving the current certificate for "
                + ", ".join(stale) + "; reload it (systemctl kill --kill-who=main "
                "--signal=HUP proftpd)"
            )
        ok, out = _config_ok(r)
        if not ok:
            return False, f"proftpd -t fails: {out[-200:]}"
        return True, f"{len(managed)} vhost(s) serve their domain certificate on port 21"
