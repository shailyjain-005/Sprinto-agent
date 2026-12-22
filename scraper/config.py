from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def load_env(path: Path = ROOT / ".env") -> None:
    """Read KEY=value lines from .env without overriding real environment variables."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_evidence_map(path: str | None = None) -> dict:
    p = Path(path or os.environ.get("EVIDENCE_MAP") or ROOT / "config" / "evidence_map.yaml")
    return yaml.safe_load(p.read_text())


def load_facts(path: str | None = None) -> str:
    """What the agent may say about Sprinto (config/sprinto_facts.yaml), as text for the prompt."""
    topics = yaml.safe_load(Path(path or ROOT / "config" / "sprinto_facts.yaml").read_text())
    return "\n".join(f"{t}:\n" + "\n".join(f"- {x}" for x in v["facts"]) for t, v in topics.items())


@dataclass
class Settings:
    gemini_api_key: str
    gemini_model: str
    hunter_api_key: str
    db_path: Path
    output_dir: Path
    user_agent: str
    request_delay: float
    sender_email: str = ""
    sender_name: str = "Sprinto"
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_password: str = ""
    test_recipient: str = ""
    allowed_recipients: tuple = ()
    resend_api_key: str = ""
    resend_from: str = "onboarding@resend.dev"

    def allowed(self) -> set[str]:
        """The only addresses the agent may ever email: TEST_RECIPIENT plus ALLOWED_RECIPIENTS."""
        return {a for a in (self.test_recipient.lower(), *self.allowed_recipients) if a}

    @classmethod
    def from_env(cls, db: str | None = None, out: str | None = None) -> "Settings":
        env = os.environ.get
        return cls(
            gemini_api_key=env("GEMINI_API_KEY", ""),
            gemini_model=env("GEMINI_MODEL", "gemini-3.5-flash-lite"),
            hunter_api_key=env("HUNTER_API_KEY", ""),
            db_path=Path(db or env("DB_PATH") or ROOT / "data" / "leads.db"),
            output_dir=Path(out or env("OUTPUT_DIR") or ROOT / "output"),
            user_agent=env("USER_AGENT", "Mozilla/5.0 (compatible; LeadResearchBot/0.1)"),
            request_delay=float(env("REQUEST_DELAY", "1.0")),
            sender_email=env("SENDER_EMAIL", "").strip(),
            sender_name=env("SENDER_NAME", "Sprinto").strip(),
            smtp_host=env("SMTP_HOST", "smtp.gmail.com").strip(),
            smtp_port=int(env("SMTP_PORT", "587")),
            smtp_password=env("SMTP_PASSWORD", "").replace(" ", "").strip(),
            test_recipient=env("TEST_RECIPIENT", "").strip(),
            allowed_recipients=tuple(x.strip().lower() for x in env("ALLOWED_RECIPIENTS", "").split(",") if x.strip()),
            resend_api_key=env("RESEND_API_KEY", "").strip(),
            resend_from=env("RESEND_FROM", "").strip() or "onboarding@resend.dev",
        )
