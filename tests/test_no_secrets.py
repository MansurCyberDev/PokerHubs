"""Cheap local secret scan over tracked text files (CI also runs gitleaks)."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATTERNS = {
    "telegram bot token": re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
    "card number": re.compile(r"\b(?:4\d{3}|5[1-5]\d{2})[ -]?\d{4}[ -]?\d{4}[ -]?\d{4}\b"),
    "private key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "password assignment": re.compile(r"(?i)\b(?:root_)?password\s*[:=]\s*['\"]?[^\s'\"]{6,}"),
}
SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ttf", ".mp4", ".db", ".ico"}


def tracked_files():
    try:
        out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
        return [ROOT / p for p in out.splitlines()]
    except (OSError, subprocess.CalledProcessError):
        return [p for p in ROOT.rglob("*") if p.is_file() and ".git" not in p.parts]


def test_no_secrets_in_tracked_files():
    hits = []
    for path in tracked_files():
        if path.suffix.lower() in SKIP_SUFFIXES or not path.is_file() or path.name == "test_no_secrets.py":
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for name, rx in PATTERNS.items():
            if rx.search(text):
                hits.append(f"{path.relative_to(ROOT)}: {name}")  # never print the value itself
    assert hits == []


def test_no_database_or_env_files_tracked():
    names = [p.name for p in tracked_files()]
    assert not [n for n in names if n.endswith((".db", ".sqlite", ".db-wal")) or n == ".env"]
