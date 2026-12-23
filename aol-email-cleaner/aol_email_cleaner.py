#!/usr/bin/env python3
"""AOL inbox cleaner.

Deterministic rule-based cleaner: connects to AOL over IMAP/SSL, scans the
Inbox for messages matching rules in rules.json, and moves matches to the
"Agent Review" folder (or reports them in dry-run mode). No LLM decisions.

Credentials come from the macOS Keychain (service: aol-email-cleaner) via the
`security` CLI, with an AOL_APP_PASSWORD environment variable fallback for
non-Mac testing. The password is never logged or printed.

Usage:
  aol_email_cleaner.py --dry-run          # report matches, move nothing
  aol_email_cleaner.py --run              # move matches (requires enabled=true)
  aol_email_cleaner.py --test             # offline self-test of rule matching
"""

import argparse
import email
import email.header
import email.policy
import email.utils
import html as html_module
import imaplib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import unicodedata
import urllib.request

APP_DIR = os.environ.get(
    "AOL_CLEANER_DIR",
    os.path.expanduser("~/Library/Application Support/aol-email-cleaner"),
)
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
RULES_PATH = os.path.join(APP_DIR, "rules.json")
STATE_PATH = os.path.join(APP_DIR, "state.json")
LOG_PATH = os.environ.get(
    "AOL_CLEANER_LOG",
    os.path.expanduser("~/Library/Logs/aol-email-cleaner.log"),
)
KEYCHAIN_SERVICE = "aol-email-cleaner"
IMAP_HOST = "imap.aol.com"
IMAP_PORT = 993
MAX_LOG_BYTES = 1_000_000


def log(msg):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line)
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > MAX_LOG_BYTES:
            shutil.move(LOG_PATH, LOG_PATH + ".old")
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def get_password(account):
    """Fetch the app password from macOS Keychain, env var fallback."""
    env_pw = os.environ.get("AOL_APP_PASSWORD")
    if env_pw:
        return env_pw
    try:
        out = subprocess.run(
            ["security", "find-generic-password",
             "-s", KEYCHAIN_SERVICE, "-a", account, "-w"],
            capture_output=True, text=True, timeout=30,
        )
        if out.returncode == 0:
            return out.stdout.rstrip("\n")
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def refresh_rules(config):
    """Best-effort fetch of the latest rules.json from the repo.

    Falls back silently to the local copy on any failure, so a network or
    repo problem can never break a scheduled run.
    """
    url = config.get("rules_url")
    if not url:
        return
    try:
        with urllib.request.urlopen(url, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data, dict) and isinstance(data.get("rules"), list):
            save_json(RULES_PATH, data)
            log("rules: refreshed from remote (%d rules)" % len(data["rules"]))
    except Exception as e:
        log("rules: remote refresh skipped (%s); using local copy" % type(e).__name__)


def decode_header_str(value):
    if not value:
        return ""
    try:
        parts = email.header.decode_header(value)
        out = []
        for text, enc in parts:
            if isinstance(text, bytes):
                out.append(text.decode(enc or "utf-8", errors="replace"))
            else:
                out.append(text)
        return "".join(out)
    except Exception:
        return str(value)


def parse_addr(header_value):
    """Return (display_name, email_address) lowered-address from a header."""
    decoded = decode_header_str(header_value)
    name, addr = email.utils.parseaddr(decoded)
    if "<" in addr or "@" not in addr:
        # unquoted display names containing '@' confuse parseaddr; take the
        # angle-bracketed address explicitly
        m = re.search(r"<([^<>\s]+@[^<>\s]+)>", decoded)
        if m:
            addr = m.group(1)
            name = decoded[:m.start()].strip().strip('"')
    return name.strip(), addr.strip().lower()


# Characters spammers substitute for Latin letters to slip past word filters:
# Cyrillic and Greek lookalikes, plus digits/capitals that mimic letters.
_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x",
    "і": "i", "ј": "j", "ѕ": "s", "һ": "h", "ԁ": "d", "ɡ": "g", "ԛ": "q",
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O",
    "Р": "P", "С": "C", "Т": "T", "Х": "X", "І": "I",
    "α": "a", "ε": "e", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p",
    "τ": "t", "υ": "u", "χ": "x",
    "​": "", "‌": "‍", "‍": "", "‎": "", "‏": "",
    "﻿": "", "­": "",
})


def fold_text(s):
    """Normalize text for lookalike-proof comparison: strip accents, map
    confusable characters to Latin, lowercase, then collapse the i/l/I/1
    family to one letter and 0 to o (a capital I is used by spammers for
    both l and i). Applied identically to rule patterns and message headers,
    so ordinary names still match themselves."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.translate(_CONFUSABLES).lower()
    return s.replace("l", "i").replace("1", "i").replace("0", "o")


def domain_in(domain, entries):
    """True if domain equals an entry or is a subdomain of one."""
    domain = (domain or "").lower()
    return any(domain == e or domain.endswith("." + e) for e in entries)


def match_rule(rule, ctx):
    """Deterministic match. Returns True if the message matches this rule.

    Header-level conditions (cheap, always evaluated first):
    - from_email: exact (case-insensitive) match on the From address, or the
      Reply-To address as a fallback.
    - display_name_contains: substring on the From or Reply-To display name,
      compared after fold_text() (case-, accent- and lookalike-insensitive).
    - from_domain_in: From address domain is (a subdomain of) one listed.
    - from_domain_not_in: From address domain is NOT (a subdomain of) any
      listed — for brand impersonation: the brand's name from a domain the
      brand does not own.
    - subject_regex: case-insensitive regex on the decoded Subject.
    - structure: a structural_flags() sign that must be present
      ("forged_message_id" or "unrelated_return_path").
    - from_regex: case-insensitive regex on the full From address (for
      families of throwaway domains that follow a naming formula).

    Content conditions (message fetched lazily, only if the header conditions
    above all passed):
    - body_contains_all: every phrase must appear in the message text.
    - body_contains_any: at least one phrase must appear.
    - body_contains_any_groups: a list of phrase lists; EACH group must
      have at least one phrase present (an AND of ORs).
    - body_regex: case-insensitive regex that must match the message text.
    - max_text_chars: the message text is at most this long (near-empty
      bodies whose payload is an attachment).
    - attachment_types_any: at least one attachment has one of these MIME
      types (e.g. application/pdf).
    - attachment_name_regex: at least one attachment filename matches.
      The token {account_local} expands to the mailbox's local part.

    Every condition present on a rule must hold (AND), so e.g. the skool.com
    rule does not block all skool.com mail, and a content signature gated to
    free-mail domains never touches newsletters or real receipts.
    """
    want_email = rule.get("from_email", "").strip().lower()
    want_name = fold_text(rule.get("display_name_contains", "").strip())
    want_domains = [d.strip().lower() for d in rule.get("from_domain_in", [])]
    banned_domains = [d.strip().lower() for d in rule.get("from_domain_not_in", [])]
    subject_re = rule.get("subject_regex", "")
    from_re = rule.get("from_regex", "")
    name_re = rule.get("display_name_regex", "")
    body_all = [p.lower() for p in rule.get("body_contains_all", [])]
    body_any = [p.lower() for p in rule.get("body_contains_any", [])]
    body_groups = [[p.lower() for p in g] for g in rule.get("body_contains_any_groups", [])]
    body_re = rule.get("body_regex", "")
    max_text = rule.get("max_text_chars")
    att_types = [t.lower() for t in rule.get("attachment_types_any", [])]
    att_name_re = rule.get("attachment_name_regex", "")

    structure = rule.get("structure", "")
    if structure and structure not in ctx.get("flags", ()):
        return False
    if not (want_email or want_name or want_domains or subject_re or from_re
            or name_re or structure
            or body_all or body_any or body_groups or body_re
            or max_text is not None or att_types or att_name_re):
        return False  # from_domain_not_in alone is never a rule
    if from_re and not re.search(from_re, ctx["from_addr"], re.I):
        return False
    # display_name_regex: case-SENSITIVE regex on the raw (unfolded) From
    # display name, for obfuscation tricks that folding would hide
    if name_re and not re.search(name_re, ctx["from_name"] or ""):
        return False

    if want_email and not (ctx["from_addr"] == want_email
                           or ctx["reply_addr"] == want_email):
        return False
    if want_name:
        haystack = fold_text("%s %s" % (ctx["from_name"], ctx["reply_name"]))
        if want_name not in haystack:
            return False
    domain = ctx["from_addr"].rsplit("@", 1)[-1]
    if want_domains and not domain_in(domain, want_domains):
        return False
    if banned_domains and domain_in(domain, banned_domains):
        return False
    if subject_re and not re.search(subject_re, ctx["subject"], re.I):
        return False
    # subject_not_regex: never match when the Subject matches (keeps receipts
    # and account mail from a sender whose marketing is blocked)
    subject_not = rule.get("subject_not_regex", "")
    if subject_not and re.search(subject_not, ctx["subject"], re.I):
        return False

    if body_all or body_any or body_groups or body_re or max_text is not None:
        body = ctx["get_body"]()
        if body is None:
            return False
        if body_all and not all(p in body for p in body_all):
            return False
        if body_any and not any(p in body for p in body_any):
            return False
        if body_groups and not all(any(p in body for p in g) for g in body_groups):
            return False
        if body_re and not re.search(body_re, body, re.I):
            return False
        if max_text is not None and len(body.strip()) > int(max_text):
            return False

    if att_types or att_name_re:
        atts = ctx["get_attachments"]()
        if atts is None:
            return False
        if att_types and not any(ct in att_types for ct, _fn in atts):
            return False
        if att_name_re and not any(re.search(att_name_re, fn, re.I)
                                   for _ct, fn in atts if fn):
            return False
    return True


def message_attachments(msg):
    """[(content_type, filename)] for every non-multipart part that carries
    a filename or is not a plain text/html body part."""
    out = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        fn = part.get_filename() or ""
        ctype = part.get_content_type().lower()
        if fn or ctype not in ("text/plain", "text/html"):
            out.append((ctype, fn))
    return out


def prepare_rules(rules, account):
    """Expand {account_local} in regex and name fields to the mailbox local
    part (regex-escaped where used inside a regex)."""
    raw_local = (account or "").split("@")[0]
    local = re.escape(raw_local)
    prepared = []
    for r in rules:
        r = dict(r)
        for key in ("subject_regex", "attachment_name_regex"):
            if r.get(key):
                r[key] = r[key].replace("{account_local}", local)
        if r.get("display_name_contains"):
            r["display_name_contains"] = r["display_name_contains"].replace(
                "{account_local}", raw_local)
        prepared.append(r)
    return prepared


def html_to_text(html):
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_module.unescape(text)
    return re.sub(r"\s+", " ", text)


def message_text(msg, lower=True):
    """Plain text of all text/plain and text/html parts (lower-cased for
    matching by default)."""
    chunks = []
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            text = payload.decode(charset, errors="replace")
        except LookupError:
            text = payload.decode("utf-8", errors="replace")
        chunks.append(html_to_text(text) if ctype == "text/html" else text)
    if lower:  # rule matching: fully whitespace-normalised, lower-cased
        return re.sub(r"\s+", " ", " ".join(chunks)).lower()
    # readable excerpt: keep line breaks, squeeze blank runs
    text = re.sub(r"[ \t]+", " ", "\n".join(chunks))
    return re.sub(r"\n\s*\n+", "\n", text).strip()


# Return-Path domains of mainstream bulk-mail services, which legitimately
# differ from the visible sender's domain.
BULK_SERVICE_DOMAINS = (
    "amazonses.com", "sendgrid.net", "sparkpostmail.com", "sparkpostmail1.com",
    "mailgun.org", "mandrillapp.com", "mcsv.net", "rsgsv.net", "mcdlv.net",
    "constantcontact.com", "ccsend.com", "mktomail.com", "mktdns.com",
    "hubspotemail.net", "klaviyomail.com", "sendinblue.com", "brevo.com",
    "mailjet.com", "mtasv.net", "mlsend.com", "e2ma.net", "createsend.com",
    "cmail19.com", "cmail20.com", "convertkit-mail.com", "convertkit-mail2.com",
    "beehiiv.com", "substack.com", "google.com", "googlegroups.com",
    "outlook.com", "exacttarget.com", "salesforce.com", "proxyvote.com",
    "broadridge.net", "govdelivery.com", "messagingfabric.com", "zendesk.com",
    "intercom-mail.com", "customeriomail.com", "postmarkapp.com", "shopifyemail.com",
    "squarespace-mail.com", "campaign-archive.com", "icontact.com", "aweber.com",
    "activehosted.com", "acems1.com", "emsend.com", "emailsrvr.com", "pphosted.com",
    "messagelabs.com", "mimecast.com", "secureserver.net", "yahoo.com", "aol.com",
    "icloud.com", "apple.com", "privaterelay.appleid.com", "medallia.com",
    "bounce.linkedin.com", "facebookmail.com", "mailchimpapp.net", "smtp.com",
    "sailthru.com", "iterable.com", "braze.com", "cheetahmail.com", "epsilon.com",
    "responsys.net", "rsys2.com", "rsys5.com", "bluehornet.com", "listrak.com",
    "omnisend.com", "drip.com", "flodesk.com", "ghost.io", "elasticemail.com",
    "socketlabs.com", "pepipost.com", "netcorecloud.net", "zohomail.com",
    "zoho.com", "freshdesk.com", "helpscout.net", "frontapp.com", "toasttab.com",
    "squareup.com", "paypal.com", "stripe.com", "docusign.net", "adobesign.com",
    "sender-sib.com", "sp2-brevo.net", "brevo.net", "mailin.fr", "icpbounce.com",
    "icontactmail1.com", "icontactmail2.com", "icontactmail3.com",
    "icontactmail4.com", "icontactmail5.com", "icontactmail6.com",
)
_REAL_3_TLDS = set("com net org edu gov mil biz xyz app dev pro top int vip one fun art "
                   "icu ltd nyc bot inc llc tel cat".split())


def _hall(headers, name):
    """All values of a header from a Message or a plain dict (tests)."""
    if hasattr(headers, "get_all"):
        return [str(v) for v in (headers.get_all(name) or [])]
    v = headers.get(name)
    return [v] if v else []


def _registrable(domain):
    parts = (domain or "").lower().strip(".").split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in (
            "co", "com", "org", "net", "gov", "ac", "edu"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _addr_domain(value):
    m = re.search(r"@([A-Za-z0-9.-]+)", value or "")
    return m.group(1).lower().strip(".") if m else ""


def structural_flags(headers, from_addr):
    """Deterministic signs of mail-merge spam infrastructure, read from the
    transport headers rather than from anything the sender chose to display.

    forged_message_id      the Message-ID's host is random letters on a
                           made-up three-letter ending (e.g. gefmsg.wph).
    unrelated_return_path  bounces go to a domain that is neither the
                           sender's, nor one that DKIM-signed the message,
                           nor a mainstream bulk-mail service (or there is
                           no bounce address at all) - and the message came
                           straight from the sending box (two hops or fewer)
                           or carries the long-obsolete DomainKey-Signature.
    Only evaluated for messages that carry Received headers, i.e. real mail."""
    flags = set()
    received = _hall(headers, "Received")
    if not received:
        return flags
    local = from_addr.split("@")[0]
    mid = _addr_domain(" ".join(_hall(headers, "Message-ID")))
    m = re.fullmatch(r"[a-z]{5,8}\.([a-z]{3})", mid)
    if m and m.group(1) not in _REAL_3_TLDS:
        flags.add("forged_message_id")
    if re.match(r"(mailer-daemon|postmaster)$", local) or not from_addr:
        return flags
    from_dom = from_addr.rsplit("@", 1)[-1]
    rp_raw = " ".join(_hall(headers, "Return-Path"))
    rp = _addr_domain(rp_raw)
    dkim = set(_registrable(d) for d in re.findall(
        r"\bd=([A-Za-z0-9.-]+)", " ".join(_hall(headers, "DKIM-Signature"))))
    # a bulk service's bounce domain matches the host that handed the mail over
    helo = set(_registrable(x) for x in re.findall(
        r"\((?:EHLO|HELO) ([A-Za-z0-9.-]+)\)", " ".join(received)))
    if rp:
        unrelated = (_registrable(rp) != _registrable(from_dom)
                     and _registrable(rp) not in dkim
                     and _registrable(rp) not in helo
                     and not domain_in(rp, BULK_SERVICE_DOMAINS))
    else:
        unrelated = True
    direct = len(received) <= 2 or bool(_hall(headers, "DomainKey-Signature"))
    if unrelated and direct and not domain_in(from_dom, FREEMAIL_DOMAINS):
        flags.add("unrelated_return_path")
    return flags


def find_matching_rule(rules, msg_headers, get_msg=lambda: None, get_body=None):
    """get_msg lazily returns the parsed full message (or None); get_body may
    override the text source (used by tests)."""
    from_name, from_addr = parse_addr(msg_headers.get("From", ""))
    reply_name, reply_addr = parse_addr(msg_headers.get("Reply-To", ""))
    cache = {}

    def cached_msg():
        if "msg" not in cache:
            cache["msg"] = get_msg()
        return cache["msg"]

    def cached_body():
        if "body" not in cache:
            if get_body is not None:
                cache["body"] = get_body()
            else:
                m = cached_msg()
                cache["body"] = message_text(m) if m is not None else None
        return cache["body"]

    def cached_attachments():
        if "atts" not in cache:
            m = cached_msg()
            cache["atts"] = message_attachments(m) if m is not None else None
        return cache["atts"]

    ctx = {
        "from_name": from_name, "from_addr": from_addr,
        "reply_name": reply_name, "reply_addr": reply_addr,
        "subject": decode_header_str(msg_headers.get("Subject", "")).strip(),
        "get_body": cached_body,
        "get_attachments": cached_attachments,
        "flags": structural_flags(msg_headers, from_addr),
    }
    for rule in rules:
        if match_rule(rule, ctx):
            return rule
    return None


def imap_connect(account, password):
    ctx = ssl.create_default_context()
    conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, ssl_context=ctx)
    conn.login(account, password)
    return conn


def ensure_folder(conn, folder):
    typ, data = conn.list()
    existing = set()
    if typ == "OK":
        for line in data or []:
            if not line:
                continue
            if isinstance(line, bytes):
                line = line.decode("utf-8", errors="replace")
            m = re.search(r' (?:"([^"]*)"|(\S+))$', line)
            if m:
                existing.add(m.group(1) or m.group(2))
    if folder not in existing:
        conn.create(folder)
        conn.subscribe(folder)
        log('folder: created "%s"' % folder)


HEADER_FIELDS = "(UID BODY.PEEK[HEADER])"  # full headers: structural rules need Return-Path, Message-ID, DKIM
FETCH_CHUNK = 200  # UIDs per bulk FETCH / processing batch


def fetch_headers(conn, uid):
    typ, data = conn.uid("FETCH", uid, HEADER_FIELDS)
    if typ != "OK" or not data or data[0] is None:
        return None
    raw = b""
    for part in data:
        if isinstance(part, tuple):
            raw = part[1]
            break
    return email.message_from_bytes(raw)


def parse_bulk_fetch(data):
    """Map UID (bytes) -> parsed header Message from a multi-message FETCH
    response. Each message arrives as a (b'<seq> (UID <n> BODY[...] {len}',
    b'<raw headers>') tuple followed by a closing b')'."""
    out = {}
    for part in data or []:
        if not isinstance(part, tuple) or len(part) < 2:
            continue
        m = re.search(rb"UID (\d+)", part[0])
        if not m:
            continue
        try:
            out[m.group(1)] = email.message_from_bytes(part[1])
        except Exception:
            continue
    return out


def fetch_headers_bulk(conn, uids):
    """Headers for many UIDs in one round trip; falls back to per-message
    fetches for anything the bulk response did not cover."""
    found = {}
    if uids:
        try:
            typ, data = conn.uid("FETCH", b",".join(uids), HEADER_FIELDS)
            if typ == "OK":
                found = parse_bulk_fetch(data)
        except imaplib.IMAP4.error as e:
            log("bulk fetch failed (%s); falling back to single fetches" % e)
    for uid in uids:
        if uid not in found:
            h = fetch_headers(conn, uid)
            if h is not None:
                found[uid] = h
    return found


BODY_FETCH_LIMIT = 200_000  # bytes; enough for any HTML invoice template


def fetch_message(conn, uid):
    """Fetch (a bounded prefix of) the full message, parsed, or None."""
    try:
        typ, data = conn.uid("FETCH", uid, "(BODY.PEEK[]<0.%d>)" % BODY_FETCH_LIMIT)
    except imaplib.IMAP4.error:
        return None
    if typ != "OK" or not data or data[0] is None:
        return None
    for part in data:
        if isinstance(part, tuple):
            try:
                return email.message_from_bytes(part[1])
            except Exception:
                return None
    return None


def fetch_body_text(conn, uid):
    """Lower-cased text of the message, or None. Only called for messages
    whose header-level conditions already matched a content rule."""
    msg = fetch_message(conn, uid)
    return message_text(msg) if msg is not None else None


def content_rule_terms(rules):
    """Union of gate domains and body phrases across content rules, for
    diagnostics."""
    domains, phrases = set(), set()
    for r in rules:
        if r.get("body_contains_all") or r.get("body_contains_any"):
            domains.update(d.lower() for d in r.get("from_domain_in", []))
            phrases.update(p.lower() for p in r.get("body_contains_all", []))
            phrases.update(p.lower() for p in r.get("body_contains_any", []))
    return domains, sorted(phrases)


def diagnose_message(conn, uid, headers, phrases):
    """Describe what a content rule would see in this message."""
    msg = fetch_message(conn, uid)
    if msg is None:
        return "  (fetch failed)"
    parts = []
    for p in msg.walk():
        if p.is_multipart():
            continue
        fn = p.get_filename() or ""
        parts.append(p.get_content_type() + ((" [%s]" % fn) if fn else ""))
    text = message_text(msg)
    hits = [ph for ph in phrases if ph in text]
    misses = [ph for ph in phrases if ph not in text]
    return ("  parts:   %s\n  text:    %d chars, starts: %r\n  hits:    %s\n  misses:  %s"
            % (", ".join(parts) or "(none)", len(text), text[:100],
               ", ".join(hits) or "-", ", ".join(misses) or "-"))


FREEMAIL_DOMAINS = (
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com",
    "yahoo.com", "icloud.com", "me.com", "mac.com", "proton.me",
    "protonmail.com", "aol.com", "comcast.net", "verizon.net", "att.net",
    "optonline.net", "msn.com",
)


SEARCH_CAP = 1000      # AOL silently truncates SEARCH results at this size
SEARCH_WINDOW_DAYS = 14


def _imap_date(days_ago):
    return time.strftime("%d-%b-%Y", time.localtime(time.time() - days_ago * 86400))


def search_window(conn, newest_days_ago, oldest_days_ago):
    """UIDs dated within (oldest_days_ago .. newest_days_ago]. A window whose
    result looks capped is split in half recursively (down to one day) so
    no messages are silently dropped."""
    crit = ["SINCE", _imap_date(oldest_days_ago)]
    if newest_days_ago > 0:
        crit += ["BEFORE", _imap_date(newest_days_ago - 1)]
    typ, data = conn.uid("SEARCH", None, *crit)
    if typ != "OK":
        raise RuntimeError("IMAP SEARCH failed")
    uids = [u for u in (data[0].split() if data and data[0] else []) if u]
    if len(uids) >= SEARCH_CAP and oldest_days_ago - newest_days_ago > 1:
        mid = (oldest_days_ago + newest_days_ago) // 2
        return search_window(conn, newest_days_ago, mid) + search_window(conn, mid, oldest_days_ago)
    return uids


def search_since(conn, lookback_days):
    """All inbox UIDs from the last lookback_days, immune to the search cap:
    one query when it fits, otherwise fixed windows from oldest to newest."""
    uids = search_window(conn, 0, lookback_days)
    if len(uids) < SEARCH_CAP and lookback_days <= SEARCH_WINDOW_DAYS * 3:
        return uids
    seen, out = set(), []
    oldest = lookback_days
    while oldest > 0:
        newest = max(0, oldest - SEARCH_WINDOW_DAYS)
        for u in search_window(conn, newest, oldest):
            if u not in seen:
                seen.add(u)
                out.append(u)
        oldest = newest
    return sorted(out, key=int)


def scan(conn, rules, state, lookback_days, diag=None, inventory=None, on_chunk=None,
         search=None):
    """Return (matches, highest_uid, examined_count).

    matches:   list of (uid, rule, info) for inbox messages matching a rule.
    diag:      if a list is given, append a diagnostic line per recent message
               from a content-rule gate domain (dry-run troubleshooting).
    inventory: if a dict is given, aggregate every UNMATCHED sender into it
               keyed by address: {name, count, last_subject, last_date,
               list_unsubscribe}. Free-mail senders are only counted under
               the key "_freemail" to keep personal correspondents out of
               reports.
    on_chunk:  optional callback(chunk_matches, examined_so_far, total)
               invoked after each batch, so callers can act (move mail,
               checkpoint stats) incrementally on long scans.
    search:    optional (terms, results_list): messages whose From or Subject
               contains any term get their text appended to results_list as
               {from, date, subject, text} (dry-run lookup of specific mail)."""
    search_terms = [t.lower() for t in (search[0] if search else [])]
    diag_domains, diag_phrases = content_rule_terms(rules) if diag is not None else (set(), [])
    diag_cutoff = time.time() - int(os.environ.get("AOL_CLEANER_DIAG_DAYS", "4")) * 86400
    typ, _ = conn.select("INBOX")
    if typ != "OK":
        raise RuntimeError("could not select INBOX")

    typ, data = conn.response("UIDVALIDITY")
    uidvalidity = data[0].decode() if data and data[0] else ""
    if state.get("uidvalidity") != uidvalidity:
        state["uidvalidity"] = uidvalidity
        state["last_uid"] = 0

    last_uid = int(state.get("last_uid", 0))
    if last_uid > 0:
        typ, data = conn.uid("SEARCH", None, "UID %d:*" % (last_uid + 1))
        if typ != "OK":
            raise RuntimeError("IMAP SEARCH failed")
        uids = [u for u in (data[0].split() if data and data[0] else []) if u]
    else:
        uids = search_since(conn, lookback_days)

    uids = [u for u in uids if int(u) > last_uid]  # "UID n:*" can echo the last-seen UID
    matches = []
    highest = max([last_uid] + [int(u) for u in uids])
    examined = 0
    for start in range(0, len(uids), FETCH_CHUNK):
        chunk = uids[start:start + FETCH_CHUNK]
        headers_by_uid = fetch_headers_bulk(conn, chunk)
        chunk_matches = []
        for uid in chunk:
            headers = headers_by_uid.get(uid)
            examined += 1
            if headers is None:
                continue
            rule = find_matching_rule(
                rules, headers, get_msg=lambda u=uid: fetch_message(conn, u))
            if search_terms:
                hay = ("%s %s" % (decode_header_str(headers.get("From", "")),
                                  decode_header_str(headers.get("Subject", "")))).lower()
                if any(t in hay for t in search_terms):
                    full = fetch_message(conn, uid)
                    search[1].append({
                        "from": decode_header_str(headers.get("From", "")).strip(),
                        "date": decode_header_str(headers.get("Date", "")).strip(),
                        "subject": decode_header_str(headers.get("Subject", "")).strip(),
                        "text": (message_text(full, lower=False) if full is not None else "")[:6000],
                    })
            if diag is not None:
                d_name, d_addr = parse_addr(headers.get("From", ""))
                d_dt = email.utils.parsedate_to_datetime(headers.get("Date", "")) \
                    if headers.get("Date") else None
                recent = d_dt is None or d_dt.timestamp() >= diag_cutoff
                if recent and d_addr.rsplit("@", 1)[-1] in diag_domains:
                    diag.append("%s <%s>\n  subject: %s\n  matched: %s\n%s" % (
                        d_name, d_addr,
                        decode_header_str(headers.get("Subject", "")).strip()[:90],
                        rule.get("id") if rule else "-",
                        diagnose_message(conn, uid, headers, diag_phrases)))
            if rule:
                from_name, from_addr = parse_addr(headers.get("From", ""))
                chunk_matches.append((uid, rule, {
                    "from_name": from_name,
                    "from_addr": from_addr,
                    "subject": decode_header_str(headers.get("Subject", "")).strip(),
                    "date": decode_header_str(headers.get("Date", "")).strip(),
                    "evidence": header_signals(headers) if rule.get("structure") else "",
                }))
            elif inventory is not None:
                i_name, i_addr = parse_addr(headers.get("From", ""))
                ent = inventory.setdefault(i_addr, {
                    "name": i_name, "count": 0, "subjects": [],
                    "last_date": "", "list_unsubscribe": False,
                    "freemail": domain_in(i_addr.rsplit("@", 1)[-1], FREEMAIL_DOMAINS)})
                ent["count"] += 1
                ent["name"] = i_name or ent["name"]
                subj = decode_header_str(headers.get("Subject", "")).strip()[:70]
                if subj not in ent["subjects"]:
                    ent["subjects"] = (ent["subjects"] + [subj])[-4:]
                ent["last_date"] = decode_header_str(headers.get("Date", "")).strip()[:16]
                ent["list_unsubscribe"] = ent["list_unsubscribe"] or bool(headers.get("List-Unsubscribe"))
        matches.extend(chunk_matches)
        if on_chunk is not None:
            on_chunk(chunk_matches, examined, len(uids))
        if len(uids) > FETCH_CHUNK:
            log("progress: %d/%d examined, %d matched so far" % (examined, len(uids), len(matches)))
    return matches, highest, len(uids)


def move_messages(conn, matches, folder):
    moved = []
    for uid, rule, info in matches:
        typ, _ = conn.uid("COPY", uid, '"%s"' % folder)
        if typ != "OK":
            log("ERROR: COPY failed for uid %s" % uid.decode())
            continue
        conn.uid("STORE", uid, "+FLAGS", r"(\Deleted)")
        moved.append((uid, rule, info))
    if moved:
        try:
            conn.uid("EXPUNGE", b",".join(u for u, _, _ in moved))
        except imaplib.IMAP4.error:
            conn.expunge()
    return moved


LISTING_FIELDS = "(UID BODY.PEEK[HEADER])"
_STD_HEADERS = set("""from to subject date message-id reply-to return-path received mime-version
content-type content-transfer-encoding list-unsubscribe list-unsubscribe-post dkim-signature
authentication-results received-spf x-apparently-to x-originating-ip arc-seal arc-message-signature
arc-authentication-results list-id sender feedback-id precedence content-length cc bcc
x-ymail-osg x-rocket-received x-yahoofilteredbulk x-ymailisg x-sonic-mf x-sonic-id""".split())


def _dom(value):
    m = re.search(r"@([A-Za-z0-9.-]+)", value or "")
    return m.group(1).lower().strip(".") if m else ""


def header_signals(h):
    """Compact structural fingerprint of a message's headers (diagnostics)."""
    auth = " ".join(" ".join(h.get_all("Authentication-Results") or []).split())
    bits = []
    for key in ("spf", "dkim", "dmarc"):
        m = re.search(r"\b%s=(\w+)" % key, auth)
        bits.append("%s=%s" % (key, m.group(1) if m else "?"))
    dk = sorted(set(d.lower() for d in re.findall(
        r"\bd=([A-Za-z0-9.-]+)", " ".join(h.get_all("DKIM-Signature") or []))))
    lu_raw = " ".join(h.get_all("List-Unsubscribe") or [])
    lu = sorted(set(re.findall(r"https?://([A-Za-z0-9.-]+)", lu_raw))
                | set(re.findall(r"mailto:[^@>]*@([A-Za-z0-9.-]+)", lu_raw)))
    recv = h.get_all("Received") or []
    ext = ""
    for r in recv:  # first hop that names an outside host
        r1 = " ".join(r.split())
        m = re.match(r"from (\S+) \(?([^)]*)\)?", r1)
        if m and not re.search(r"yahoo|aol\.|127\.0\.0\.1|^10\.", m.group(1) + " " + m.group(2)):
            ext = (m.group(1) + " " + m.group(2))[:70]
            break
    extra = sorted(set(k.lower() for k in h.keys()) - _STD_HEADERS)
    return "rp=%s mid=%s dkimd=%s lu=%s %s nrecv=%d recv=[%s] to=%s xh=%s" % (
        _dom(h.get("Return-Path", "")) or "-", _dom(h.get("Message-ID", "")) or "-",
        ",".join(dk) or "-", ",".join(lu)[:90] or "-", " ".join(bits), len(recv), ext,
        _dom(h.get("To", "")) or ("none" if not h.get("To") else "odd"),
        ",".join(extra)[:160] or "-")


def junk_folder_listing(conn, rules, limit=700):
    """Dry-run aid: list the newest messages (by UID, i.e. by arrival in the
    folder) of the inbox and every spam/bulk/junk/trash folder, noting which
    rule, if any, would catch each one, with a structural header fingerprint.
    Lets the operator see what the owner filed as junk by hand and what
    unmatched mail has in common."""
    out = []
    typ, data = conn.list()
    names = []
    for line in (data or []) if typ == "OK" else []:
        if isinstance(line, bytes):
            line = line.decode("utf-8", errors="replace")
        m = re.search(r' (?:"([^"]*)"|(\S+))$', line or "")
        if m:
            names.append(m.group(1) or m.group(2))
    out.append("folders: " + " | ".join(names))
    for name in names:
        if not re.search(r"^inbox$|^spam$|trash", name, re.I):
            continue
        typ, _ = conn.select('"%s"' % name, readonly=True)
        if typ != "OK":
            out.append("== %s: could not open" % name)
            continue
        typ, data = conn.uid("SEARCH", None, "ALL")
        uids = [u for u in (data[0].split() if typ == "OK" and data and data[0] else []) if u]
        lim = limit if re.search(r"^inbox$|trash", name, re.I) else 250
        out.append("== %s: %d message(s), newest %d shown (uid | rule | from | date | subject | signals)"
                   % (name, len(uids), min(lim, len(uids))))
        uids = uids[-lim:]
        for start in range(0, len(uids), FETCH_CHUNK):
            chunk = uids[start:start + FETCH_CHUNK]
            hdrs = {}
            try:
                typ, data = conn.uid("FETCH", b",".join(chunk), LISTING_FIELDS)
                if typ == "OK":
                    hdrs = parse_bulk_fetch(data)
            except imaplib.IMAP4.error:
                pass
            for uid in chunk:
                h = hdrs.get(uid)
                if h is None:
                    continue
                rule = find_matching_rule(rules, h)
                name_, addr = parse_addr(h.get("From", ""))
                rt = parse_addr(h.get("Reply-To", ""))[1] if h.get("Reply-To") else ""
                out.append("%s | %s | %s <%s>%s | %s | %s | %s" % (
                    uid.decode(), rule.get("id") if rule else "-", name_, addr,
                    (" reply-to:" + rt) if rt and rt != addr else "",
                    decode_header_str(h.get("Date", "")).strip()[:22],
                    decode_header_str(h.get("Subject", "")).strip()[:70],
                    header_signals(h)))
    return "\n".join(out)


def format_report(matches, dry_run, folder):
    lines = []
    verb = "WOULD MOVE" if dry_run else "MOVED"
    for _, rule, info in matches:
        lines.append(
            "%s -> %s\n  rule:    %s\n  from:    %s <%s>\n  subject: %s\n  date:    %s"
            % (verb, folder, rule.get("label", rule.get("id", "?")),
               info["from_name"] or "(no display name)", info["from_addr"],
               info["subject"] or "(no subject)",
               info["date"] + (("\n  signals: " + info["evidence"]) if info.get("evidence") else "")))
    return "\n".join(lines)


def write_stats(data):
    """Write run stats JSON for the dashboard (path via AOL_CLEANER_STATS)."""
    path = os.environ.get("AOL_CLEANER_STATS")
    if path:
        try:
            save_json(path, data)
        except OSError:
            pass


def notify(config, message):
    """Send a notification via the configured command (message on stdin)."""
    cmd = config.get("notify_command")
    if not cmd:
        return
    try:
        subprocess.run(cmd, shell=True, input=message.encode(),
                       timeout=60, capture_output=True)
    except (OSError, subprocess.TimeoutExpired) as e:
        log("notify: failed (%s)" % type(e).__name__)


def run(dry_run):
    config = load_json(CONFIG_PATH, {})
    account = config.get("account") or os.environ.get("AOL_ACCOUNT")
    if not account:
        log("ERROR: no account configured (config.json 'account')")
        return 2
    enabled = config.get("enabled") or os.environ.get("AOL_CLEANER_ENABLED") == "1"
    if not dry_run and not enabled:
        log("cleanup not enabled yet (config 'enabled' is false); refusing to move mail")
        return 2

    refresh_rules(config)
    ruleset = load_json(RULES_PATH)
    if not ruleset or not isinstance(ruleset.get("rules"), list):
        log("ERROR: rules.json missing or invalid at %s" % RULES_PATH)
        notify(config, "AOL cleaner ERROR: rules.json missing or invalid")
        return 2
    rules = prepare_rules(ruleset["rules"], account)
    folder = ruleset.get("target_folder", "Agent Review")

    password = get_password(account)
    if not password:
        log("ERROR: no app password in Keychain (service %r, account %r)"
            % (KEYCHAIN_SERVICE, account))
        notify(config, "AOL cleaner ERROR: app password missing from Keychain")
        return 2

    state = load_json(STATE_PATH, {}) if not dry_run else {}
    lookback = int(os.environ.get("AOL_CLEANER_LOOKBACK",
                                  config.get("lookback_days", 30)))

    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    mode = "dry-run" if dry_run else "run"

    try:
        conn = imap_connect(account, password)
    except imaplib.IMAP4.error as e:
        log("ERROR: IMAP authentication failed: %s" % e)
        notify(config, "AOL cleaner: AUTHENTICATION FAILED — the app password "
                       "may have been revoked. A new one is needed.")
        write_stats({"time": now_iso, "mode": mode, "ok": False,
                     "error": "authentication failed"})
        return 1
    except (OSError, ssl.SSLError) as e:
        log("ERROR: could not connect to %s: %s" % (IMAP_HOST, e))
        notify(config, "AOL cleaner ERROR: could not connect to AOL IMAP (%s)" % e)
        write_stats({"time": now_iso, "mode": mode, "ok": False,
                     "error": "connection failed"})
        return 1

    try:
        if not dry_run:
            ensure_folder(conn, folder)
        diag = [] if (dry_run and os.environ.get("AOL_CLEANER_DIAG") == "1") else None
        inventory = {} if (dry_run and os.environ.get("AOL_CLEANER_INVENTORY") == "1") else None
        search_env = os.environ.get("AOL_CLEANER_SEARCH", "").strip()
        search = ([t.strip() for t in search_env.split(",") if t.strip()], []) \
            if (dry_run and search_env) else None

        # Real runs move each batch as soon as it is scanned and checkpoint
        # the stats, so a long (e.g. one-year) run that hits a time limit
        # still keeps everything it has done so far.
        moved = []

        def move_chunk(chunk_matches, examined, total):
            if chunk_matches:
                moved.extend(move_messages(conn, chunk_matches, folder))
            by_rule = {}
            for _, r, _i in moved:
                lbl = r.get("label", r.get("id", "?"))
                by_rule[lbl] = by_rule.get(lbl, 0) + 1
            write_stats({"time": now_iso, "mode": mode, "ok": True,
                         "scanned": examined, "matched": len(moved),
                         "moved": len(moved), "by_rule": by_rule,
                         "partial": examined < total})

        matches, highest_uid, scanned = scan(conn, rules, state, lookback,
                                             diag=diag, inventory=inventory,
                                             on_chunk=None if dry_run else move_chunk,
                                             search=search)
        log("scan: %d message(s) examined, %d match(es)" % (scanned, len(matches)))

        if dry_run:
            report = format_report(matches, dry_run=True, folder=folder)
            if not matches:
                report = "No matching messages in the last %d days." % lookback
            if diag is not None:
                report += ("\n\n===== CONTENT-RULE DIAGNOSTICS (%d recent free-mail messages) =====\n"
                           % len(diag)) + "\n\n".join(diag)
            if search is not None:
                report += "\n\n===== SEARCH RESULTS for %s (%d messages) =====" % (
                    ", ".join(search[0]), len(search[1]))
                for h in search[1]:
                    report += "\n\n--- From: %s | %s\n    Subject: %s\n%s" % (
                        h["from"], h["date"], h["subject"], h["text"])
            if inventory is not None:
                rows = sorted(inventory.items(), key=lambda kv: -kv[1]["count"])
                lines = ["%3d | %s%s | %s <%s> | %s | %s" % (
                    e["count"], "list" if e["list_unsubscribe"] else "    ",
                    " free" if e["freemail"] else "",
                    e["name"] or "(no name)", addr, e["last_date"],
                    " || ".join(e["subjects"]))
                    for addr, e in rows]
                report += ("\n\n===== INBOX SENDER INVENTORY (unmatched, last %d days) =====\n"
                           "count | list? | sender | last date | recent subjects\n%s"
                           % (lookback, "\n".join(lines)))
            if os.environ.get("AOL_CLEANER_JUNKLIST") == "1":
                report += "\n\n===== JUNK FOLDER LISTING =====\n" + junk_folder_listing(conn, rules)
            by_rule = {}
            for _, rule, _info in matches:
                label = rule.get("label", rule.get("id", "?"))
                by_rule[label] = by_rule.get(label, 0) + 1
            write_stats({"time": now_iso, "mode": mode, "ok": True,
                         "scanned": scanned, "matched": len(matches),
                         "moved": 0, "by_rule": by_rule})
            report_path = os.environ.get("AOL_CLEANER_REPORT")
            if report_path:
                # write details to a file (e.g. a CI artifact) and keep
                # stdout — which may be publicly visible — to counts only
                with open(report_path, "w") as f:
                    f.write(report + "\n")
                print("dry run: %d match(es); details written to report file"
                      % len(matches))
            else:
                print("\n===== DRY RUN REPORT =====")
                print(report)
                print("==========================")
            return 0

        # matches were already moved batch-by-batch via move_chunk
        state["last_uid"] = highest_uid
        save_json(STATE_PATH, state)

        quiet = os.environ.get("AOL_CLEANER_QUIET") == "1"
        for _, rule, info in moved:
            if quiet:
                # public CI logs: rule label only, no sender/subject details
                log("moved: [%s] 1 message" % rule.get("label"))
            else:
                log('moved: [%s] %s <%s> — "%s"'
                    % (rule.get("label"), info["from_name"], info["from_addr"],
                       info["subject"]))
        by_rule = {}
        for _, rule, _info in moved:
            label = rule.get("label", rule.get("id", "?"))
            by_rule[label] = by_rule.get(label, 0) + 1
        write_stats({"time": now_iso, "mode": mode, "ok": True,
                     "scanned": scanned, "matched": len(matches),
                     "moved": len(moved), "by_rule": by_rule})
        if moved:
            notify(config, "AOL cleaner: moved %d message(s) to \"%s\":\n\n%s"
                   % (len(moved), folder, format_report(moved, dry_run=False, folder=folder)))
        return 0
    except Exception as e:
        log("ERROR: run failed: %s: %s" % (type(e).__name__, e))
        notify(config, "AOL cleaner ERROR: %s: %s" % (type(e).__name__, e))
        write_stats({"time": now_iso, "mode": mode, "ok": False,
                     "error": "%s: %s" % (type(e).__name__, e)})
        return 1
    finally:
        try:
            conn.logout()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Offline self-test of the matching logic (no network, no credentials).

TEST_CASES = [
    # (From header, Reply-To header, expected rule id or None)
    ("Fast5GInternet <shop@dailycartstore.info>", "", "fast5g-internet"),
    # Scott Galloway / Prof G were un-blocked at the owner's request (Nov 26)
    ("Scott Galloway <profgmedia@substack.com>", "", None),
    ("Scott Galloway & Ed Elson <profgmedia+markets-newsletter@substack.com>", "", None),
    ("AI Automation Agency Hub <noreply@skool.com>", "", "ai-automation-agency-skool"),
    # skool.com WITHOUT the AI Automation Agency name must NOT match
    ("Some Other Community <noreply@skool.com>", "", None),
    ("The Economist Today <newsletters@e.economist.com>", "", "economist-today"),
    ("NBA Top Shot <no-reply@nbatopshot.com>", "", "nba-top-shot"),
    ("Manifold <no-reply@manifold.markets>", "", "manifold"),
    ("The Prof G Pod <podcast@profgmedia.com>", "", None),
    ("HorsepowerDuck <hp@duck.example>", "", "horsepowerduck"),
    # folding makes H0rsep0werDuck equal to HorsepowerDuck; the earlier rule wins
    ("H0rsep0werDuck <hp0@duck.example>", "", "horsepowerduck"),
    ("Costa Dentistry <office@costadentistry.com>", "", "costa-dentistry"),
    ("YCharts <team@ycharts.com>", "", "ycharts"),
    # match via Reply-To address
    ("Random Display <bounce@mailer.example>", "Shop <shop@dailycartstore.info>", "fast5g-internet"),
    ("YourInsuranceTeamataflac <westlanehomes@westlanehomes.in>", "", "fake-aflac-address"),
    ("YourInsuranceTeam-Aflac <random123@other-domain.example>", "", "yourinsuranceteam-name"),
    ("Discord <noreply@discord.com>", "", "discord"),
    ("Yutori <notifications_at_yutori_com_x@privaterelay.appleid.com>", "", "yutori"),
    # Nov 5 batch: throwaway domains with rotating local parts, plus the names
    ("VehicleProtectionUSA Affiliate. <sharonmcmahon@alittleluxury.in>", "", "alittleluxury-domain"),
    ("VehicleProtectionUSA Affiliate. <other@unrelated-esp.example>", "", "vehicleprotection-name"),
    ("U.S.C.C.A ConcealedCarry. <content@therenovationguide.info>", "", "therenovationguide-domain"),
    ("U.S.C.C.A ConcealedCarry. <x@unrelated-esp.example>", "", "concealedcarry-name"),
    ("U.S.C.C.A Map Offer <y@unrelated-esp.example>", "", "uscca-dotted-name"),
    ("Welcome - to your FI00RING Deal! <service@worldcartdirect.org>", "", "worldcartdirect-domain"),
    # 0-for-O and I-for-l lookalikes fold to the plain words
    ("Welcome - to your FI00RING Deal! <z@unrelated-esp.example>", "", "flooring-deal-name"),
    (".YóurCàr -- Insuráncè. <Clinique@offersource.in>", "", "offersource-domain"),
    # accents stripped before comparing
    (".YóurCàr -- Insuráncè. <w@unrelated-esp.example>", "", "yourcar-insurance-name"),
    # a real flooring store or insurer must not be caught by the name rules
    ("Floor & Decor <news@e.flooranddecor.com>", "", None),
    ("GEICO <geico@email.geico.com>", "", None),
    # Nov 6 batch
    ("Pure Living Daily <avendoriquex@jackman-tipple.co.uk>", "", "jackman-tipple-domain"),
    ("Pure Living Daily <q@unrelated-esp.example>", "", "pure-living-daily-name"),
    ("Stat_Department <qagwqsmrijy@bartiancreative.com>", "", "bartiancreative-domain"),
    ("Stat_Department <r@unrelated-esp.example>", "", "stat-department-name"),
    ("1Step <northvista@hippodromesolute.de>", "", "hippodromesolute-domain"),
    ("Find Car Insurance Quotes.. <belk@homestyleworks.in>", "", "homestyleworks-domain"),
    ("Find Car Insurance Quotes.. <s@unrelated-esp.example>", "", "find-car-insurance-quotes-name"),
    # a statistics department at a real school must not be caught
    ("Statistics Department <stats@columbia.edu>", "", None),
    # Nov 10 batch
    ("GlobeLife0ffer. <direct@yourdailystore.info>", "", "yourdailystore-domain"),
    ("GlobeLife0ffer. <t@unrelated-esp.example>", "", "globelifeoffer-name"),
    ("GLP-1Delivered <AxyvoraCore@zyeagency.com>", "", "zyeagency-domain"),
    ("GLP-1Delivered <u@unrelated-esp.example>", "", "glp1delivered-name"),
    ("See If You Could Save Móney with FBZ <news@everydaystylestore.com>", "", "everydaystylestore-domain"),
    ("See If You Could Save Móney with FBZ <v@unrelated-esp.example>", "", "fbz-money-name"),
    ("BF.Omaha <qbdlsrv@venanswer.org>", "", "venanswer-domain"),
    ("BF.Omaha <w@unrelated-esp.example>", "", "bf-omaha-name"),
    ("Food Benefits Team <narev@jcjbelief.com>", "", "jcjbelief-domain"),
    ("Food Benefits Team <x@unrelated-esp.example>", "", "food-benefits-team-name"),
    ("OxiGuard <guadalupecrider@financetechreport.com>", "", "financetechreport-domain"),
    ("OxiGuard <y@unrelated-esp.example>", "", "oxiguard-name"),
    # the real Globe Life and Omaha Steaks must not be caught by the name rules
    ("Globe Life <customerservice@globelifeinsurance.com>", "", None),
    ("Omaha Steaks <omahasteaks@email.omahasteaks.com>", "", None),
    # Nov 13 batch
    ("H0ME - InsuranceReview. <email@smarthomeharbor.info>", "", "smarthomeharbor-domain"),
    ("H0ME. - InsuranceReview. <shop@shoptheworld.info>", "", "shoptheworld-domain"),
    ("H0ME - InsuranceReview. <a@unrelated-esp.example>", "", "insurancereview-name"),
    ("Civil Eats <estheroakley@onsitehomeclaims.com>", "", "onsitehomeclaims-domain"),
    ("Civil Eats <b@unrelated-esp.example>", "", "fake-civil-eats-name"),
    ("Civil Eats <news@civileats.com>", "", None),
    ("Americor - Financial...!! <Shop@shopwithtrust.info>", "", "shopwithtrust-domain"),
    ("Americor - Financial...!! <c@unrelated-esp.example>", "", "fake-americor-name"),
    ("The Thoughtful Note <pleasantx@dracoofficemate.com>", "", "dracoofficemate-domain"),
    ("The Thoughtful Note <d@unrelated-esp.example>", "", "thoughtful-note-name"),
    ("Empire Today\u00ae, The Flooring Partner <joyannreid+the-joy@unrelated-esp.example>", "", "fake-empire-today-name"),
    ("Empire Today <offers@email.empiretoday.com>", "", None),
    # Nov 26 review: junk and scams
    ("Atlas Obscura <brittneystovall@financeflashpoint.com>", "", "junk-domains-nov26"),
    ("Cardchase@freedom <dazzling@harvest.solublechortle.net>", "", "junk-domains-nov26"),
    ("Atlas Obscura <z@unrelated-esp.example>", "", "fake-atlas-obscura-name"),
    ("Atlas Obscura <newsletter@atlasobscura.com>", "", None),
    ("Sephora Cyber Week <>", "", "fake-sephora-name"),
    ("Sephora <shop@beauty.sephora.com>", "", None),
    ("J0lN @ A.A.R.P. <e@unrelated-esp.example>", "", "aarp-dotted-name"),
    ("AARP <aarp@email.aarp.org>", "", None),
    ("5G H0ME lnternet 0ffers <f@unrelated-esp.example>", "", "home-internet-offers-name"),
    (".\u00c1T&T_lnternet0ffers <g@unrelated-esp.example>", "", "internetoffers-name"),
    ("EmpireT0day\u00ae FIooring0ffers - Partner. <h@unrelated-esp.example>", "", "fake-empiretoday-joined-name"),
    (".Empire\u00ae FlooringPARTNERS <i@unrelated-esp.example>", "", "flooringpartners-name"),
    ("Trader Joe's <j@unrelated-esp.example>", "", "fake-trader-joes-name"),
    ("Walmart Black Friday <k@unrelated-esp.example>", "", "fake-walmart-bf-name"),
    ("Walmart <help@walmart.com>", "", None),
    ("Sheila Kalita <lvezbbzfyhdvxxqk@gmail.com>", "", "fake-order-gmail-1"),
    # Nov 27 batch + obfuscation-pattern rules
    ("hello@twistedwillowwellness.com <hello@twistedwillowwellness.com>", "", "twistedwillow-domain"),
    ("Envato Market <news_at_m_market_envato_com_z4pvfmtvgf_c7b547b6@privaterelay.appleid.com>", "", "envato-name"),
    ("Upwork <upwork_at_email_upwork_com_9zcp8z4wkr_af902918@privaterelay.appleid.com>", "", "upwork-name"),
    ("WashUp GO <consistesem@dfcbeen.com>", "", "junk-domains-nov27"),
    ("Benefits Information <Seattle@mkrbase.net>", "", "junk-domains-nov27"),
    ("Inc Navien <navien_inc@birdeye.com>", "", "navien-survey"),
    ("BlackFridayPromotions... <upgrade@homeupgrade.info>", "", "junk-domains-nov27"),
    ("Globelife_0ffer.. <Dailydeals@dailydiscountpoint.info>", "", "junk-domains-nov27"),
    ("Avant <zeteo@homeenhancementservices.info>", "", "junk-domains-nov27"),
    # the tricks themselves, from addresses never seen before
    ("NIGHTVISI0N_PR0... <a@brand-new.example>", "", "name-zero-for-o"),
    ("SomeBrand 0ffers <a@brand-new.example>", "", "name-zero-for-o"),
    (".Fresh Deals <a@brand-new.example>", "", "name-leading-punct"),
    ("Great Savings.. <a@brand-new.example>", "", "name-trailing-dots"),
    ("Big Sale...!! <a@brand-new.example>", "", "name-trailing-dots"),
    ("Quote_Department <a@brand-new.example>", "", "name-underscore-joined"),
    ("Nice Things <kendra@cozyhomenest.in>", "", "junk-tld-keyword-domain"),
    ("Nice Things <belk@brand-new.example>", "", "brand-localpart-wrong-domain"),
    # look-alikes of those tricks that are legitimate and must stay
    ("Your Bathr00m Upgrade. <a@brand-new.example>", "", "name-zero-for-o"),
    ("Harbor Freight <x@abrogateamino.org>", "", "junk-domains-dec15"),
    ("The Wakeup from Sean McNulty <d@gambitcandidacy.com>", "", "junk-domains-dec15"),
    ("10 Favorite Things <b@shop.commentcarmela.info>", "", "junk-tld-keyword-domain"),
    ("Laura Geller <>", "Exclusive Savings", "empty-from-address"),
    ("Endurance-AffiIiates. <a@brand-new.example>", "", "name-trailing-dot-word"),
    ("FORTlVA SUPPORT <a@brand-new.example>", "", "name-lowercase-l-in-caps"),
    ("MEDVl Concierge <a@brand-new.example>", "", "name-lowercase-l-in-caps"),
    ("Blue Lume GIasses <a@brand-new.example>", "", "name-capital-i-for-l"),
    ("Kendra <k@cozylivingspot.info>", "", "junk-tld-keyword-domain"),
    ("LinkedIn <jobs-noreply@linkedin.com>", "", None),
    ("BlueLume.OpticaI <a@brand-new.example>", "", "name-capital-i-for-l"),
    ("CamTrackPro - Holiday Sale. <a@brand-new.example>", "", "name-trailing-dot-word"),
    ("T-Mo==rbil==re ==rOffe==rrs <a@brand-new.example>", "", "name-broken-encoding"),
    ("CAR INSURANCE Quotes <deals@awideproductcollection.com>", "", "junk-domains-dec23"),
    ("OpenAI <noreply@tm.openai.com>", "", None),
    ("Amazon.com <auto-confirm@amazon.com>", "Your Amazon.com order", None),
    ("AlphaSignal <briefing@alphasignal.ai>", "x", "alphasignal"),
    ("The Pragmatic Engineer <pragmaticengineer+the-pulse@substack.com>", "x", "pragmatic-engineer-substack"),
    ("Substack <no-reply@substack.com>", "5 more", None),
    ("Uber Eats <uber@uber.com>", "Hungry?", None),
    ("CVS ExtraCare <extracare@mystore.cvs.com>", "x", None),
    ("JetBlue <jetblueairways@marketing.jetblue.com>", "x", None),
    ("Coinbase <no-reply@mail.coinbase.com>", "x", None),
    ("CampInTouch <do-not-reply@auth.campminder.com>", "", None),
    ("Chipinaw & SIlver Lake <info@chipinaw.com>", "", None),
    ("Buzz <no-reply@auth.builderlab.xyz>", "Verify your email address", None),
    ("GIobeLife Offer <a@brand-new.example>", "", "name-capital-i-for-l"),
    ("HousehoId - Protections <a@brand-new.example>", "", "name-capital-i-for-l"),
    ("DIRECTV <a@directv.com>", "", None),
    ("OpenAI <noreply@openai.com>", "", None),
    ("Liz McIntyre <liz@firm.example>", "", None),
    ("Smith Bros. <a@firm.example>", "", None),
    ("Dunder Mifflin Corp. <a@firm.example>", "", None),
    ("Michael Burry <michaeljburry@substack.com>", "", "michael-burry-substack"),
    ("Scott Galloway & Ed Elson <profgmedia+markets-newsletter@substack.com>", "", None),
    ("Auth0 <no-reply@auth0.com>", "", None),
    ("Acme Inc. <billing@acme.com>", "", None),
    ("John Smith Jr. <jsmith@lawfirm.example>", "", None),
    ("john_doe <john_doe@gmail.com>", "", None),
    ("Top 10 Lists <news@lists.example>", "", None),
    ("Belk <belk@email.belk.com>", "", None),
    ("Home Depot <homedepot@email.homedepot.com>", "", None),
    ("H2O Wireless <care@h2owireless.com>", "", None),
    # real companies the owner chose to keep
    ("Uber Eats <ubereats@uber.com>", "", None),
    ("Lend ing F0R BAD Cred it <pldaxswkqetmvra@wish-montenegro.com>", "", "loan-spam-address"),
    ("Lend ing F0R BAD Cred it <zznewrandom@other-spam-domain.example>", "", "loan-spam-name"),
    ("ProductReportCard.com <support@productreportcard.com>", "", "productreportcard-address"),
    ("ProductReportCard.com <bulk@some-esp.example>", "", "productreportcard-name"),
    ("Bloomingdale's Loyallist <bloomingdalesloyallist@loyallist.bloomingdales.com>", "", "bloomingdales-loyallist"),
    # Rye / Rye Brook Recreation un-blocked at the owner's request (Nov 26)
    ("Rye Recreation <info@communitypass.net>", "", None),
    ("Rye Brook Recreation <info@communitypass.net>", "", None),
    ("libertyroofingupgrade <hello@smartcartnow.net>", "", "smartcartnow-spam"),
    ("ReliefMDBetterLiving <hello@smartcartnow.net>", "", "smartcartnow-spam"),
    ("IndigoMastercardOffer <visible@visiblecreditline.net>", "", "indigo-mastercard-spam"),
    ("The Capitol Theatre <thecapitoltheatre@engage.ticketmaster.com>", "", "capitol-theatre"),
    ("events_at_mail_stubhub_com_kbfhk86xk4_18b287e2 <events_at_mail_stubhub_com_kbfhk86xk4_18b287e2@privaterelay.appleid.com>", "", "stubhub-events"),
    ("Yorkville Tennis Club LLC <confirm@mindbodyonline.com>", "", "yorkville-tennis"),
    ("Acme Markets <acmemarkets@p.acmemarkets.com>", "", "acme-markets-address"),
    ("Acme Markets <deals@other.acmemarkets.com>", "", "acme-markets-name"),
    ("Robert Guest at The Economist <newsletters_at_e_economist_com_bdthcywf5s_2f0f01cb@privaterelay.appleid.com>", "", "economist-today"),
    ("Anonymous Sender <newsletters_at_e_economist_com_bdthcywf5s_2f0f01cb@privaterelay.appleid.com>", "", "economist-relay"),
    ("Reddit <noreply_at_redditmail_com_zrjbnry8sg_c9f7a9cf@privaterelay.appleid.com>", "", "reddit"),
    ("NFL Preseason <NFL@email.nfl.com>", "", "nfl"),
    ("Elevate NY <elevate.ny@loyalty-plus.com>", "", "elevate-ny"),
    ("American Collectors Insurance <info@americancollectors.com>", "", "american-collectors-address"),
    ("Facebook <reminders@facebookmail.com>", "", "facebook-reminders"),
    ("Facebook <security@facebookmail.com>", "", None),
    ("Hayim on Facebook <friendupdates@facebookmail.com>", "", "facebook-all-but-security"),
    ("Facebook Friend Suggestions <friendsuggestion@facebookmail.com>", "", "facebook-all-but-security"),
    ("Petco <petco@e.petco.com>", "", "petco"),
    ("Petco <x@other.petco.example>", "", "petco-name"),
    ("Appointment Trader <community@appointment-trader.com>", "", "appointment-trader-address"),
    ("Vehicle Protections U S A Affiliates <hello@buyexpresshub.com>", "", "buyexpresshub-spam"),
    (".H.G.VPromo. <reminder@bestbuybasket.info>", "", "bestbuybasket-spam"),
    ("Joshua Kliniske <hajiagas7@gmail.com>", "", "geeksquad-scam-1"),
    ("Offeredge <kaniadaliya521@gmail.com>", "", "geeksquad-scam-2"),
    ("msbb224 <Xavrunqelomizatrekivo@rfhsolid.com>", "", "rfhsolid-spam"),
    ("KeepsHairGrowthSecret <Modern@moderncarthub.com>", "", "moderncarthub-spam"),
    ("SPHomeWarranty <market@buymoremarket.com>", "", "buymoremarket-spam"),
    ("libertyroofingupgrade <noreply@saveeveryday.info>", "", "saveeveryday-spam"),
    ("libertyroofingupgrade <whatever@next-new-domain.example>", "", "libertyroofing-name"),
    ("Your’s_AutoInsurance. <anything@rotating.example>", "", "yours-autoinsurance-name"),
    ("Your's_AutoInsurance. <anything@rotating.example>", "", "yours-autoinsurance-name"),
    ("Mikayla Parisian <keirbrbnrshdbbdbd@gmail.com>", "", "geeksquad-scam-3"),
    # rotating-name spam mill on one address
    ("lendwysefundIng <newsletters@shopping-choicepro.com>", "", "shopping-choicepro-spam"),
    ("Big Screen Deals <newsletters@shopping-choicepro.com>", "", "shopping-choicepro-spam"),
    # lookalike characters: capital I for l, accents, Cyrillic letters
    ("lendwysefundIng <x@brand-new-domain.example>", "", "lendwyse-name"),
    # (the name rules sit earlier in the list, so they win over the address rules)
    ("Iibertyroofingupgrade. <hello@buymorestore.info>", "", "libertyroofing-name"),
    ("Iibertyroofingupgrade. <x@fourth-domain.example>", "", "libertyroofing-name"),
    ("AutóInsurancé <noreply@dreamhome-space.info>", "", "yours-autoinsurance-name"),
    ("AutóInsurancé <x@fifth-domain.example>", "", "yours-autoinsurance-name"),
    ("Some Newsletter <noreply@dreamhome-space.info>", "", "dreamhome-space-spam"),
    ("Some Newsletter <hello@buymorestore.info>", "", "buymorestore-spam"),
    ("Тhе Ecоnomist Today <x@relay.example>", "", "economist-today"),
    # brand impersonation: brand name from a domain the brand doesn't own
    ("State Farm Insurance <redstorm@dearhunk.com>", "", "fake-statefarm-address"),
    ("State Farm Insurance <promo@some-random-host.example>", "", "fake-statefarm-name"),
    # ... but the real brand from its own (sub)domain is left alone
    ("State Farm <statefarm@email.statefarm.com>", "", None),
    ("SouthUnIversIty <shop@grandshophub.info>", "", "grandshophub-spam"),
    ("SouthUnIversIty <x@sixth-domain.example>", "", "southuniversity-name"),
    ("Personal - Loan. <concierge@trendyshop-zone.com>", "", "trendyshop-zone-spam"),
    ("Zip-HUDHomes.com <hello@buymorestore.info>", "", "buymorestore-spam"),
    ("Zip-HUDHomes.com <x@seventh-domain.example>", "", "zip-hudhomes-name"),
    # the real university, written normally, is not the spam name
    ("South University Admissions <info@southuniversity.edu>", "", None),
    # the mailbox's own name used as a sender name (scare-mail), any domain
    ("msbb224 <vortexgravity@wwdhuman.org>", "", "scare-photos-1"),
    ("Congrats msbb224 <x@eleventh-domain.example>", "", "mailbox-name-as-sender"),
    # brand impersonation vs. the real brands
    ("GElC0 <steak@khxbutton.com>", "", "fake-geico-address"),
    ("GElC0 <x@twelfth-domain.example>", "", "fake-geico-name"),
    ("GEICO <geico@email.geico.com>", "", None),
    ("Amazon Deals <deals@thehappybuyer.com>", "", "throwaway-shop-domain-pattern"),
    ("Amazon Deals <x@thirteenth-domain.example>", "", "fake-amazon-name"),
    ("Amazon.com <order-update@amazon.com>", "", None),
    ("Paramount + 0ffers. <x@fourteenth-domain.example>", "", "fake-paramount-name"),
    ("Paramount+ on Prime Video <no-reply@channels.primevideo.com>", "", None),
    # hospitals send real MyChart mail from their own domains: untouched
    ("donotreply_mychart@ehmchealth.org <donotreply_mychart@ehmchealth.org>", "", None),
    # the widened throwaway pattern catches the new mills unseen...
    ("Anything <news@luxestylehub.org>", "", "throwaway-shop-domain-pattern"),
    ("Anything <point@homecomfortpoint.in>", "", "throwaway-shop-domain-pattern"),
    # ... but not real retailers with similar words
    ("FreshDirect <freshdirect@email.freshdirect.com>", "", None),
    ("Best Buy <info@bestbuy.com>", "", None),
    ("QuickBooks <quickbooks@notification.intuit.com>", "", None),
    # display name that is itself an address, unquoted
    ("support@ipsenforcement.com <support@ipsenforcement.com>", "", "fake-parking-violation"),
    ("return@amazon.com <return@amazon.com>", "", None),
    ("AmerIca ResIdentIal ServIces. <hello@buymorestore.info>", "", "buymorestore-spam"),
    ("AmerIca ResIdentIal ServIces. <x@eighth-domain.example>", "", "america-residential-name"),
    ("Your Trusted HomeWarranty Provider <shop@buyhavenhub.com>", "", "buyhavenhub-spam"),
    ("Your Trusted HomeWarranty Provider <x@ninth-domain.example>", "", "homewarranty-name"),
    ("MetalRoofing InnovationsQuote <shop@buyhavenhub.com>", "", "buyhavenhub-spam"),
    ("MetalRoofing InnovationsQuote <x@tenth-domain.example>", "", "metalroofing-name"),
    # a real home-warranty company writes it as two words: untouched
    ("American Home Shield <news@ahs.com>", "", None),
    ("Window Nation - 0ffers <newsletter@homecomfort-zone.info>", "", "homecomfort-zone-spam"),
    ("Window Nation - 0ffers <promo@another-junk-host.example>", "", "window-nation-impersonation"),
    ("Window Nation <offers@email.windownation.com>", "", None),
    # the throwaway-domain naming formula catches new mills before they're listed
    ("Brand New Pitch <hello@buysavvyhub.info>", "", "throwaway-shop-domain-pattern"),
    ("Brand New Pitch <shop@trendydealsmart.com>", "", "throwaway-shop-domain-pattern"),
    ("Brand New Pitch <newsletter@homevaluezone.net>", "", "throwaway-shop-domain-pattern"),
    # ... but ordinary retailers do not fit it
    ("Best Buy <BestBuyInfo@emailinfo.bestbuy.com>", "", None),
    ("The Home Depot <homedepot@email.homedepot.com>", "", None),
    ("Shopify <noreply@shopify.com>", "", None),
    ("Target <target@e.target.com>", "", None),
    # other towns / businesses on shared platforms must NOT match
    ("Scarsdale Parks Dept <info@communitypass.net>", "", None),
    ("Some Yoga Studio <confirm@mindbodyonline.com>", "", None),
    # innocents must not match
    ("Mom <mom@example.com>", "", None),
    ("Chase <no.reply.alerts@chase.com>", "", None),
    ("Substack <no-reply@substack.com>", "", None),
]


SCAM_BODY = """<html><body><table><tr><td><b>GEEK</b> SQUAD</td></tr></table>
DATE: 10 Sep 2026 HELP DESK:+1 (816) 216-8408
<p>Dear msbb224@aol.com,</p><p>We hope you&rsquo;ve been enjoying our services.
We have renewed your Geek Squad subscription.</p><b>Billing Summary:</b>
Invoice Id: OQ-R2PE-L3BT2WFQRLNAPQ Transaction Id: 846821
<table><tr><td>Personal Subscription Plan</td><td>Internet Security Plan</td>
<td>Auto Debit</td><td>$234.99</td><td>Successful</td></tr></table>
<p>If you did not authorize this transaction, you have 12 hours to initiate a
cancellation ... HELP DESK:+1 (816) 216-8408</p>
<small>Copyright, 2024 Windows Defender. All Rights Reserved.</small></body></html>"""

SCAM_BODY_V2 = """<html><body><h2>Receipt</h2><p>Thank you for your order.</p>
<table><tr><td>GEEK<b>SQUAD</b></td><td>September 16, 2026<br>$539.00<br>+1 (805) 612 9185</td></tr></table>
<h3>McAfee+ Ultimate 3 Years Subscription Renewal</h3>
<p>We've received your Best Buy order. Your card will be charged within 24 hours.
Questions? Connect with us at: <a href="tel:+18056129185">+1 (805) 612 9185</a>.</p>
<p>Total: $539.00<br>Invoice Id: #MXR-61927<br>Description / Plan: McAfee+ Ultimate Family Plan</p>
<p>License Key : xxxxx xxxxx xxxxx F3L7A</p>
<p>You have 24 hours to stop this charge if you have not done so previously. Don't hesitate to
get in touch with our customer service to cancel your annual subscription and receive a refund.</p>
<p>Tech Support Team<br>GeekSquad Inc.</p></body></html>"""

# (From header, Subject, raw body, expected rule id or None)
STRUCT_TEST_CASES = [
    # (raw headers, expected rule id)
    ("Received: from 77.32.148.109 (EHLO ke.d.newesp-example.com)\nReceived: from y\n"
     "From: Team TranscriptAPI <hello@mail.transcriptapi.com>\nReturn-Path: <b@ke.d.newesp-example.com>\n"
     "Message-ID: <1@x>\nDKIM-Signature: v=1; d=mail.transcriptapi.com; s=a\nSubject: Maintenance\n\n", None),
    ("Received: from 1.2.3.4 (EHLO drone105.ral.icpbounce.com)\nReceived: from y\n"
     "From: ONS Patient Relations <contact@onsmd.com>\nReturn-Path: <b@icontactmail4.com>\n"
     "Message-ID: <1@x>\nDKIM-Signature: v=1; d=onsmd.com; s=a\nSubject: Seminar\n\n", None),
    ("Received: from 38.47.191.187 (EHLO madmjr.xyz)\nReceived: from y\nFrom: ShopRite <b@lonerouge.com>\n"
     "Return-Path: <x@adaway.org>\nMessage-ID: <1@lonerouge.com>\nDKIM-Signature: v=1; d=lonerouge.com; s=a\n"
     "Subject: Save Big\n\n", "unrelated-return-path"),
    ("Received: from x\nReceived: from y\nFrom: ALDI <m@lewcome.org>\nReturn-Path: <b@adaway.org>\n"
     "Message-ID: <1@nkqjll.kbn>\nDKIM-Signature: v=1; d=lewcome.org; s=a\nSubject: Recipes\n\n", "forged-message-id"),
    ("Received: from x\nReceived: from y\nFrom: The Guardian <n@closejbq.com>\n"
     "Return-Path: <a@vz.anarchicsparrow.com>\nMessage-ID: <1@closejbq.com>\n"
     "DKIM-Signature: v=1; d=closejbq.com; s=a\nSubject: Five tech predictions\n\n", "unrelated-return-path"),
    ("Received: from x\nReceived: from y\nFrom: Hollister <h@wlscourt.com>\nMessage-ID: <1@wlscourt.com>\n"
     "DKIM-Signature: v=1; d=wlscourt.com; s=a\nSubject: LAST DAY\n\n", "unrelated-return-path"),
    ("Received: from x\nReceived: from y\nFrom: Westchester Tennis Center <f@shared1.ccsend.com>\n"
     "Return-Path: <a@in.constantcontact.com>\nMessage-ID: <1@synd.ccsend.com>\n"
     "DKIM-Signature: v=1; d=auth.ccsend.com; s=a\nSubject: Camp\n\n", None),
    ("Received: from x\nReceived: from y\nFrom: Apple <no_reply@email.apple.com>\n"
     "Return-Path: <b@email.apple.com>\nMessage-ID: <1@email.apple.com>\nSubject: Your receipt\n\n", None),
    ("Received: from x\nReceived: from y\nReceived: from z\nFrom: Streamlit team <s@snowflake.com>\n"
     "Return-Path: <b@potomac1050.mktomail.com>\nMessage-ID: <1@x>\n"
     "DKIM-Signature: v=1; d=snowflake.com; s=a\nSubject: news\n\n", None),
    ("Received: from x\nFrom: Mail Delivery <MAILER-DAEMON@aol.com>\nMessage-ID: <1@aol.com>\nSubject: Failure\n\n", None),
    ("Received: from x\nReceived: from y\nFrom: Old Friend <pal@gmail.com>\nReturn-Path: <pal@gmail.com>\n"
     "Message-ID: <CAF1@mail.gmail.com>\nSubject: hi\n\n", None),
    ("Received: from x\nReceived: from y\nFrom: GitHub <notifications@github.com>\n"
     "Return-Path: <noreply@github.com>\nMessage-ID: <a/b@github.com>\nSubject: Run failed\n\n", None),
]

BODY_TEST_CASES = [
    ("Bezel <team@getbezel.com>", "You've Received an Offer | Explorer II 42 / White", "", None),
    ("Bezel <team@getbezel.com>", "Your Rolex is live on Bezel!", "", None),
    ("Bezel <team@getbezel.com>", "New request for a watch in your inventory", "", None),
    ("Sales Advisory <advisory@everywatch.com>", "You have a new offer on your Rolex Explorer II 216570", "", None),
    ("EveryWatch <newsletter@everywatch.com>", "Mark, Your Weekly Watch Insights.", "", "everywatch"),
    ("American Airlines <loyalty@loyalty.ms.aa.com>", "Mark, view your June 2026 account summary", "", None),
    ("American Airlines <loyalty@loyalty.ms.aa.com>", "Earn miles with AAdvantage partners and offers", "", "aadvantage-promo"),
    ('Amazon.com <store-news@amazon.com>', 'We found something you might like', "", 'amazon-recommendations'),
    ('Amazon.com <store-news@amazon.com>', 'How to spot and avoid scams', "", None),
    ('DoorDash <no-reply_at_doordash_com_abc_1@privaterelay.appleid.com>', 'This 50% code has your name on it', "", "doordash-promo"),
    ('DoorDash <no-reply_at_doordash_com_abc_1@privaterelay.appleid.com>', 'Busy week? Save 50% on 3 orders', "", "doordash-promo"),
    ('DoorDash <no-reply_at_doordash_com_abc_1@privaterelay.appleid.com>', 'Order Confirmation for Mark', "", None),
    ('Hilton Honors <noreply@h5.hilton.com>', "We're giving the gift of Silver", "", 'hilton-honors-promo'),
    ('Hilton Honors <noreply@h5.hilton.com>', 'Your reservation confirmation', "", None),
    ('Bezel <team@getbezel.com>', 'Auctions Drop 917: 140 watches', "", 'bezel'),
    ('Bloomberg <subscriptions@message.bloomberg.com>', 'Save $260 before the offer ends', "", 'bloomberg-subscription-offers'),
    # the HTML-receipt variant with no PDF, new wording, phone number in body
    ("Philip M. Lawson <randomname@gmail.com>", "Receipt", SCAM_BODY_V2, "fake-receipt-scam-content-v2"),
    # a friend on gmail mentioning McAfee and a renewal, but no phone-number hook: untouched
    ("Old Friend <friend@gmail.com>", "antivirus?",
     "<p>Do you still use McAfee? My subscription renewal came up and customer service was useless.</p>", None),
    # same text from a corporate domain is outside the free-mail gate
    ("Best Buy <BestBuyInfo@emailinfo.bestbuy.com>", "Your receipt", SCAM_BODY_V2, None),
    # the rotating-identity scam: new name, new gmail address, same template
    ("Jayne Mann <qzv81hd@gmail.com>", "Re: Thank You for Your Order UCTVDI06OHE8P32",
     SCAM_BODY, "fake-invoice-scam-content"),
    ("Jordan Flores <lkj3h2g@outlook.com>", "Re: Thank You for Your Order PZEF7K13F3",
     SCAM_BODY, "fake-invoice-scam-content"),
    # identical body from a corporate domain is outside the free-mail gate
    ("Best Buy <receipts@emailinfo.bestbuy.com>", "Your Geek Squad renewal",
     SCAM_BODY, None),
    # a real person on gmail mentioning one of the phrases must not match
    ("Old Friend <friend@gmail.com>", "trip costs",
     "<p>Hey! Billing summary for the trip is attached. Lunch Friday?</p>", None),
    # a genuine-looking receipt lacking the scam hooks must not match
    ("Some Store <orders@gmail.com>", "Your order",
     "<p>Thanks for your order. Billing Summary: $20. Questions? Reply here.</p>", None),
]


def _mime(from_h, subject, text, pdf_name=None, html=None):
    """Build a realistic multipart message for tests."""
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.mime.application import MIMEApplication
    m = MIMEMultipart("mixed")
    m["From"], m["Subject"] = from_h, subject
    if html:
        alt = MIMEMultipart("alternative")
        alt.attach(MIMEText(text, "plain"))
        alt.attach(MIMEText(html, "html"))
        m.attach(alt)
    else:
        m.attach(MIMEText(text, "plain"))
    if pdf_name:
        pdf = MIMEApplication(b"%PDF-1.4 x", "pdf", Name=pdf_name)
        pdf.add_header("Content-Disposition", "attachment", filename=pdf_name)
        m.attach(pdf)
    return email.message_from_bytes(m.as_bytes())


# (message, expected rule id or None) — full-message (attachment) tests,
# evaluated with the mailbox local part fixed to "msbb224".
def MIME_TEST_CASES():
    return [
        # the PDF-invoice scam family: random gmail identity, code-only body
        (_mime("Jayne Mann <failasufmiftachul8946@gmail.com>",
               "Re: Thank You for Your Order UCTVDI06OHE8P32", "UCTVDI06OHE8P32",
               pdf_name="20260910_msbb224_OQ-R2PE-L3BT.pdf"), "fake-invoice-pdf-named-for-account"),
        # same family, different subject wording -> still caught by the filename
        (_mime("Mikayla Parisian <keirbrbnrshdb@gmail.com>",
               "This invoice 735PM includes", "9B33TU",
               pdf_name="20260831_msbb224_JMDA0202F.pdf"), "fake-invoice-pdf-named-for-account"),
        # order-subject variant with a differently named PDF
        (_mime("Brandon Johnson <faisallinggar8636@gmail.com>",
               "Thank You for Your Order V3FPNKA4WL05LZ8", "V3FPNKA4WL05LZ8",
               pdf_name="invoice.pdf"), "fake-invoice-pdf-order-subject"),
        # family member on gmail with a real note and a PDF: must NOT match
        (_mime("Allison Baumrind <abaumrind09@gmail.com>", "Re: Welcome to Math AIS!",
               "Hi Nicole, thank you for reaching out! Attached is the form we talked "
               "about, let me know if anything else is needed for Mollie's schedule.",
               pdf_name="20260910_schedule_final.pdf"), None),
        # a friend forwarding a genuine receipt with a long body: must NOT match
        (_mime("Friend <friend@gmail.com>", "Re: Thank you for your order",
               "Here's the receipt for the thing you asked me to grab; "
               "let me know if the size is right and I'll return it otherwise.",
               pdf_name="receipt.pdf"), None),
        # code-only body but no attachment at all: must NOT match
        (_mime("Someone <someone@gmail.com>", "Re: Thank You for Your Order ABC123", "ABC123"), None),
    ]


def self_test():
    here = os.path.dirname(os.path.abspath(__file__))
    ruleset = load_json(os.path.join(here, "rules.json")) or load_json(RULES_PATH)
    rules = prepare_rules(ruleset["rules"], "msbb224@aol.com")
    failures = 0
    # bulk FETCH response parsing (two messages + closing parens, as imaplib returns them)
    fake = [(b"1 (UID 101 BODY[HEADER.FIELDS (FROM SUBJECT)] {40}", b"From: A <a@x.com>\r\nSubject: one\r\n\r\n"), b")",
            (b"2 (UID 102 BODY[HEADER.FIELDS (FROM SUBJECT)] {40}", b"From: B <b@y.com>\r\nSubject: two\r\n\r\n"), b")"]
    parsed = parse_bulk_fetch(fake)
    ok = set(parsed) == {b"101", b"102"} and parsed[b"102"]["Subject"] == "two"
    print("%s  bulk FETCH parsing -> %s" % ("PASS" if ok else "FAIL", sorted(parsed)))
    failures += 0 if ok else 1
    for msg, expected in MIME_TEST_CASES():
        rule = find_matching_rule(rules, msg, get_msg=lambda m=msg: m)
        got = rule["id"] if rule else None
        status = "PASS" if got == expected else "FAIL"
        if got != expected:
            failures += 1
        print("%s  From=%-55s expected=%-28s got=%s  [mime]" % (status, msg["From"], expected, got))
    for from_h, reply_h, expected in TEST_CASES:
        rule = find_matching_rule(rules, {"From": from_h, "Reply-To": reply_h})
        got = rule["id"] if rule else None
        status = "PASS" if got == expected else "FAIL"
        if got != expected:
            failures += 1
        print("%s  From=%-55s expected=%-28s got=%s" % (status, from_h, expected, got))
    for raw, expected in STRUCT_TEST_CASES:
        h = email.message_from_string(raw)
        rule = find_matching_rule(rules, h)
        got = rule["id"] if rule else None
        status = "PASS" if got == expected else "FAIL"
        if got != expected:
            failures += 1
        print("%s  From=%-55s expected=%-28s got=%s  [struct]" % (status, h["From"], expected, got))
    for from_h, subject, body, expected in BODY_TEST_CASES:
        msg = email.message_from_string(body, policy=email.policy.default)
        msg.set_type("text/html")
        text = message_text(msg)
        rule = find_matching_rule(rules, {"From": from_h, "Subject": subject},
                                  get_body=lambda t=text: t)
        got = rule["id"] if rule else None
        status = "PASS" if got == expected else "FAIL"
        if got != expected:
            failures += 1
        print("%s  From=%-55s expected=%-28s got=%s  [body]" % (status, from_h, expected, got))
    total = len(TEST_CASES) + len(STRUCT_TEST_CASES) + len(BODY_TEST_CASES) + len(MIME_TEST_CASES()) + 1
    print("\n%d/%d passed" % (total - failures, total))
    return 0 if failures == 0 else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true",
                      help="report matches without moving anything")
    mode.add_argument("--run", action="store_true",
                      help="move matching messages to the review folder")
    mode.add_argument("--test", action="store_true",
                      help="offline self-test of rule matching")
    args = ap.parse_args()
    if args.test:
        sys.exit(self_test())
    sys.exit(run(dry_run=args.dry_run))


if __name__ == "__main__":
    main()
