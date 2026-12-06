"""The structure and security rules of docs/ARCHITECTURE.md, checked by reading the source.

These fail when someone (or some agent) breaks a rule, even if every feature still works.
"""

import re
from pathlib import Path

from concierge.platform import db as dbmod

ROOT = Path(__file__).resolve().parent.parent / "concierge"
LAYERS = ["platform", "connectors", "channels", "brain", "skills", "tenants", "orchestrator"]

# layer -> the layers it may import from
ALLOWED = {
    "platform": set(),
    "connectors": {"platform"},
    "channels": {"platform", "tenants"},  # the sender re-checks the allowlist (tenants/people.py) before every send
    "brain": {"platform", "channels", "skills"},
    "skills": {"platform", "connectors", "brain"},
    "tenants": {"platform", "connectors", "channels", "brain"},
    "orchestrator": {"platform", "channels", "brain", "skills", "tenants"},
}
IMPORT = re.compile(r"^\s*(?:from|import) concierge\.(\w+)", re.M)


def sources(layer: str) -> list[Path]:
    return sorted((ROOT / layer).rglob("*.py"))


def test_layers_only_import_what_they_are_allowed_to():
    problems = []
    for layer in LAYERS:
        for path in sources(layer):
            for target in set(IMPORT.findall(path.read_text())) - {layer}:
                if target in LAYERS and target not in ALLOWED[layer]:
                    problems.append(f"{path.relative_to(ROOT)} imports concierge.{target}")
    assert problems == []


def test_only_the_registry_layer_touches_the_unscoped_database():
    """Skills, the brain, channels and connectors get a ScopedDB. They must never name the
    registry collections or reach for the real database behind it."""
    forbidden = re.compile(r"\bTENANTS\b|\bORGS\b|\bCONNECT_LINKS\b|\.raw\b|platform\.db\b(?! import)")
    problems = [str(p.relative_to(ROOT)) for layer in ("skills", "brain", "channels", "connectors")
                for p in sources(layer) if forbidden.search(p.read_text())]
    assert problems == []


def test_every_collection_is_classified():
    """A new collection must be declared tenant-scoped or platform-level, deliberately."""
    names = {v for k, v in vars(dbmod).items() if k.isupper() and isinstance(v, str) and k not in {"TENANT_FIELD"}}
    platform_level = {dbmod.TENANTS, dbmod.ORGS, dbmod.CONNECT_LINKS}
    assert names == set(dbmod.TENANT_SCOPED) | platform_level
    assert not set(dbmod.TENANT_SCOPED) & platform_level


def test_whatsapp_is_sent_from_one_place_only():
    """post_message (the call to Meta) may only be used by the sender gate."""
    users = [str(p.relative_to(ROOT)) for p in ROOT.rglob("*.py")
             if "post_message(" in p.read_text() and "channels/whatsapp" not in str(p)]
    assert users == []


def test_secrets_are_secret_typed_and_redacted():
    from pydantic import SecretStr

    from concierge.platform.config import Settings
    s = Settings(_env_file=None, **{name: "value-1234567890" for name, f in Settings.model_fields.items()
                                    if f.annotation is SecretStr})
    secret_fields = {n for n, f in Settings.model_fields.items() if f.annotation is SecretStr}
    looks_secret = {n for n in Settings.model_fields if re.search(r"secret|token|key|uri", n)}
    assert looks_secret - {"mail_client_secret_expires"} <= secret_fields  # a date, not a secret
    assert len(s.secret_values()) == len(secret_fields)  # every secret is known to the log redactor
    assert "value-1234567890" not in repr(s)
