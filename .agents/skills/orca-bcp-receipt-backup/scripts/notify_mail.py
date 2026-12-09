#!/usr/bin/env python3
"""Gmail SMTP + macOS Keychain notification helper for Karte-BCP-Local.

Stores non-secret configuration in logs/mail_config.json (chmod 0600, gitignored)
and reads the Gmail App Password from macOS Keychain (service: karte-bcp-smtp).
Never logs passwords or patient PII.
"""

import argparse
import getpass
import json
import os
import smtplib
import socket
import ssl
import subprocess
import sys
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

REPO_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_DIR / "logs" / "mail_config.json"
DEFAULT_SMTP_HOST = "smtp.gmail.com"
DEFAULT_SMTP_PORT = 587
DEFAULT_KEYCHAIN_SERVICE = "karte-bcp-smtp"
SECURITY_BIN = "/usr/bin/security"


def resolve_config_path(config_path: Optional[str] = None) -> Path:
    if config_path:
        return Path(config_path).expanduser()
    env_path = os.environ.get("BCP_MAIL_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_CONFIG_PATH


def mask_email(addr: str) -> str:
    addr = (addr or "").strip()
    if "@" not in addr:
        return "***" if addr else "(unset)"
    local, domain = addr.split("@", 1)
    if len(local) <= 1:
        masked_local = "*"
    else:
        masked_local = local[0] + "***"
    return f"{masked_local}@{domain}"


def load_mail_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    path = resolve_config_path(config_path)
    data: Dict[str, Any] = {}
    if path.is_file():
        with open(path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
            if isinstance(loaded, dict):
                data = loaded

    smtp_host = (
        os.environ.get("BCP_SMTP_HOST", "").strip()
        or str(data.get("smtp_host", "")).strip()
        or DEFAULT_SMTP_HOST
    )
    port_raw = (
        os.environ.get("BCP_SMTP_PORT", "").strip()
        or str(data.get("smtp_port", "")).strip()
        or str(DEFAULT_SMTP_PORT)
    )
    try:
        smtp_port = int(port_raw)
    except ValueError:
        smtp_port = DEFAULT_SMTP_PORT

    from_addr = (
        os.environ.get("BCP_MAIL_FROM", "").strip()
        or str(data.get("from_addr", "")).strip()
    )
    to_addr = (
        os.environ.get("BCP_MAIL_TO", "").strip()
        or str(data.get("to_addr", "")).strip()
        or from_addr
    )
    keychain_service = (
        os.environ.get("BCP_KEYCHAIN_SERVICE", "").strip()
        or str(data.get("keychain_service", "")).strip()
        or DEFAULT_KEYCHAIN_SERVICE
    )
    keychain_account = (
        str(data.get("keychain_account", "")).strip()
        or from_addr
    )

    return {
        "config_path": str(path),
        "config_exists": path.is_file(),
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "from_addr": from_addr,
        "to_addr": to_addr,
        "keychain_service": keychain_service,
        "keychain_account": keychain_account,
    }


def get_keychain_password(account: str, service: str) -> Tuple[Optional[str], str]:
    if not account or not service:
        return None, "keychain account/service is empty"
    try:
        proc = subprocess.run(
            [SECURITY_BIN, "find-generic-password", "-a", account, "-s", service, "-w"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception as exc:
        return None, f"failed to invoke security CLI: {exc}"

    if proc.returncode != 0:
        return None, f"keychain entry not found (service={service})"

    pw = proc.stdout.strip()
    if not pw:
        return None, f"keychain password is empty (service={service})"
    return pw, "ok"


def send_alert_email(
    subject: str,
    body: str,
    config_path: Optional[str] = None,
) -> Tuple[bool, str]:
    """Send a UTF-8 email via Gmail SMTP using Keychain-stored App Password.

    Returns (success, status_message) without raising on unconfigured mail or SMTP errors.
    """
    try:
        cfg = load_mail_config(config_path)
    except Exception as exc:
        return False, f"mail not configured (invalid config: {exc})"

    if not cfg["from_addr"] or not cfg["to_addr"]:
        return False, f"mail not configured (missing config or addresses at {cfg['config_path']})"

    password, kc_msg = get_keychain_password(cfg["keychain_account"], cfg["keychain_service"])
    if not password:
        return False, f"mail not configured ({kc_msg})"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["from_addr"]
    msg["To"] = cfg["to_addr"]
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    msg.set_content(body, charset="utf-8")

    try:
        tls_ctx = ssl.create_default_context()
        with smtplib.SMTP(cfg["smtp_host"], cfg["smtp_port"], timeout=30) as smtp:
            smtp.ehlo()
            smtp.starttls(context=tls_ctx)
            smtp.ehlo()
            smtp.login(cfg["from_addr"], password)
            smtp.send_message(msg)
        return True, f"sent to {mask_email(cfg['to_addr'])}"
    except Exception as exc:
        return False, f"SMTP send failed ({type(exc).__name__}: {exc})"


def run_setup(config_path: Optional[str] = None) -> int:
    path = resolve_config_path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    existing: Dict[str, Any] = {}
    if path.is_file():
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    existing = loaded
        except Exception:
            existing = {}

    default_from = str(existing.get("from_addr", "")).strip()
    prompt_from = f"送信元 Gmail アドレス{f' [{mask_email(default_from)}]' if default_from else ''}: "
    from_addr = input(prompt_from).strip() or default_from
    if not from_addr or "@" not in from_addr:
        print("ERROR: 有効な Gmail アドレスを入力してください。", file=sys.stderr)
        return 1

    default_to = str(existing.get("to_addr", "")).strip() or from_addr
    to_addr = input(f"通知先メールアドレス [未入力で送信元と同じ {mask_email(default_to)}]: ").strip() or default_to
    if not to_addr or "@" not in to_addr:
        print("ERROR: 有効な通知先メールアドレスを入力してください。", file=sys.stderr)
        return 1

    app_pw_raw = getpass.getpass("Google アプリパスワード（16文字・非表示入力）: ")
    app_pw = "".join(app_pw_raw.split())
    if not app_pw:
        print("ERROR: アプリパスワードが空です。", file=sys.stderr)
        return 1

    service = str(existing.get("keychain_service", "")).strip() or DEFAULT_KEYCHAIN_SERVICE
    proc = subprocess.run(
        [
            SECURITY_BIN,
            "add-generic-password",
            "-U",
            "-a",
            from_addr,
            "-s",
            service,
            "-T",
            SECURITY_BIN,
            "-w",
            app_pw,
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        print(f"ERROR: Keychain 登録に失敗しました: {proc.stderr.strip()}", file=sys.stderr)
        return 1

    cfg_payload = {
        "smtp_host": DEFAULT_SMTP_HOST,
        "smtp_port": DEFAULT_SMTP_PORT,
        "from_addr": from_addr,
        "to_addr": to_addr,
        "keychain_service": service,
        "keychain_account": from_addr,
    }
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.tmp"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg_payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    os.chmod(path, 0o600)

    print(
        f"保存完了: config={path} (mode 0600), "
        f"from={mask_email(from_addr)}, to={mask_email(to_addr)}, "
        f"keychain_service={service}"
    )
    print("次のコマンドで疎通テストを行ってください: python3 scripts/notify_mail.py --test")
    return 0


def run_check_config(config_path: Optional[str] = None) -> int:
    try:
        cfg = load_mail_config(config_path)
    except Exception as exc:
        print(f"ERROR: failed to load mail config: {exc}", file=sys.stderr)
        return 1
    pw, kc_msg = get_keychain_password(cfg["keychain_account"], cfg["keychain_service"])
    print(f"config_path     : {cfg['config_path']} (exists={cfg['config_exists']})")
    print(f"smtp            : {cfg['smtp_host']}:{cfg['smtp_port']}")
    print(f"from_addr       : {mask_email(cfg['from_addr'])}")
    print(f"to_addr         : {mask_email(cfg['to_addr'])}")
    print(f"keychain_service: {cfg['keychain_service']}")
    print(f"keychain_status : {'OK (password stored)' if pw else f'MISSING ({kc_msg})'}")
    return 0 if (cfg["from_addr"] and cfg["to_addr"] and pw) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Karte-BCP-Local Gmail SMTP notification helper")
    parser.add_argument("--config", help="Override mail_config.json path")
    parser.add_argument("--setup", action="store_true", help="Interactive setup for Gmail address & Keychain app password")
    parser.add_argument("--check-config", action="store_true", help="Check mail config and Keychain status (masked)")
    parser.add_argument("--test", action="store_true", help="Send a PII-free test notification email")
    parser.add_argument("--subject", help="Email subject")
    parser.add_argument("--body", help="Email body text")
    parser.add_argument("--body-file", help="Read email body from file")
    args = parser.parse_args()

    if args.setup:
        return run_setup(args.config)

    if args.check_config:
        return run_check_config(args.config)

    if args.test:
        host = socket.gethostname()
        subject = f"[Karte-BCP テスト通知] メール送信疎通確認 ({host})"
        body = (
            "Karte-BCP-Local のメール通知テストです。\n"
            f"ホスト: {host}\n"
            "このメールに患者個人情報（PII/PHI）は含まれていません。\n"
            "平日21時の定期同期・再起動検知・差分取りこぼし検知の通知先として正しく設定されています。\n"
        )
        ok, msg = send_alert_email(subject, body, config_path=args.config)
        print(f"Test email result: ok={ok}, detail={msg}")
        return 0 if ok else 1

    if args.subject:
        body = args.body or ""
        if args.body_file:
            with open(args.body_file, "r", encoding="utf-8") as f:
                body = f.read()
        ok, msg = send_alert_email(args.subject, body, config_path=args.config)
        print(f"Email result: ok={ok}, detail={msg}")
        return 0 if ok else 1

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
