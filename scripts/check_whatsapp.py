"""Check the WhatsApp side: the number, its account, and WHICH APPS get its webhooks.

    .venv/bin/python scripts/check_whatsapp.py

Uses WA_ACCESS_TOKEN, WA_PHONE_NUMBER_ID, WA_WABA_ID, WA_APP_ID, WA_GRAPH_VERSION from .env.
Read-only (GET requests only). Exit code 0 = all good, 1 = something to fix.

The most important check: GET /<WABA_ID>/subscribed_apps must list ONLY our
"concierge-app" app. Any other app (especially the front-desk bot's "other-app",
which was opted in to all current and future WhatsApp accounts) would receive
the MD's messages. If one shows up, the script prints the exact fix.
"""

import asyncio
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from concierge.platform.config import get_settings  # noqa: E402

KNOWN_OTHER_APPS = {"100000000000005": "other-app (the front-desk bot's app)"}
PHONE_FIELDS = "display_phone_number,verified_name,code_verification_status,quality_rating,platform_type,status,name_status"


def analyse_subscribed_apps(data: dict, our_app_id: str) -> tuple[bool, list[str]]:
    """data = JSON of GET /<WABA_ID>/subscribed_apps. OK only if our app is the ONLY one."""
    apps = [(item.get("whatsapp_business_api_data") or {}) for item in (data.get("data") or [])]
    lines, ours_found, others = [], False, []
    for app in apps:
        app_id, name = str(app.get("id", "?")), app.get("name", "?")
        if our_app_id and app_id == our_app_id:
            ours_found = True
            lines.append(f"      ✓ {name} ({app_id}) - ours")
        else:
            others.append(app_id)
            label = KNOWN_OTHER_APPS.get(app_id, "NOT OURS")
            lines.append(f"      ✗ {name} ({app_id}) - {label}")
    if not apps:
        lines.append("      (no apps subscribed)")

    ok = ours_found and not others
    if not our_app_id:
        lines.insert(0, "FAIL  WA_APP_ID is not set in .env, so I can't tell which app is ours")
        return False, lines
    if others:
        lines.insert(0, "FAIL  other apps are subscribed to the concierge-app WhatsApp account. They receive the MD's messages!")
        lines.append("      Fix: the WhatsApp setup guide step 5b (DELETE with a token of THAT app), then run this again.")
    elif not ours_found:
        lines.insert(0, "FAIL  concierge-app is not subscribed, so no webhooks will arrive. Fix: the WhatsApp setup guide step 5c.")
    else:
        lines.insert(0, "PASS  only concierge-app is subscribed to the WhatsApp account")
    return ok, lines


def analyse_phone(phone: dict, waba_numbers: dict, our_phone_id: str) -> tuple[bool, list[str]]:
    ids = {str(n.get("id")) for n in (waba_numbers.get("data") or [])}
    lines = [f"      {k}: {v}" for k, v in phone.items() if k != "id"]
    if our_phone_id in ids:
        lines.insert(0, "PASS  WA_PHONE_NUMBER_ID belongs to WA_WABA_ID")
        ok = True
    else:
        lines.insert(0, "FAIL  WA_PHONE_NUMBER_ID is not one of this WhatsApp account's numbers (check .env)")
        ok = False
    if len(ids) > 1:
        lines.append(f"WARN  the concierge-app account has {len(ids)} numbers; expected only the MD bot's number")
    return ok, lines


async def main() -> int:
    s = get_settings()
    base = f"https://graph.facebook.com/{s.wa_graph_version}"
    headers = {"Authorization": f"Bearer {s.wa_access_token.get_secret_value()}"}

    async with httpx.AsyncClient(timeout=20, headers=headers) as http:
        async def get(path: str, params: dict | None = None) -> dict:
            r = await http.get(f"{base}/{path}", params=params)
            if r.status_code != 200:
                err = (r.json() if r.headers.get("content-type", "").startswith("application/json") else {}).get("error", {})
                raise RuntimeError(f"GET {path} -> HTTP {r.status_code}: {err.get('message', r.text[:200])}")
            return r.json()

        try:
            subscribed = await get(f"{s.wa_waba_id}/subscribed_apps")
            if s.wa_phone_number_id:
                phone = await get(s.wa_phone_number_id, {"fields": PHONE_FIELDS})
                numbers = await get(f"{s.wa_waba_id}/phone_numbers")
        except RuntimeError as exc:
            print(f"FAIL  {exc}")
            print("      Check WA_ACCESS_TOKEN (system user concierge-bot, assigned to the concierge-app app AND account).")
            return 1

    if s.wa_phone_number_id:
        ok_phone, phone_lines = analyse_phone(phone, numbers, s.wa_phone_number_id)
    else:  # right after creating the WhatsApp account, before the number exists
        ok_phone, phone_lines = True, ["SKIP  phone checks (WA_PHONE_NUMBER_ID not set yet)"]
    ok_apps, app_lines = analyse_subscribed_apps(subscribed, s.wa_app_id)
    print("\n".join(phone_lines))
    print("\n".join(app_lines))
    return 0 if (ok_phone and ok_apps) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
