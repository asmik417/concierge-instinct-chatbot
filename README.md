# Concierge Instinct

A personal concierge on WhatsApp for busy people. It reads the owner's mailbox, tells them what
matters, answers questions about their email, drafts replies they approve, and alerts them when
something urgent arrives. One service runs many separate accounts.

## What it does

- **Digest.** "What should I read today?" returns counts by category and the important emails,
  each with a button that opens it in Outlook.
- **Questions.** "Summarise the email from the bank", "who is waiting for my reply?", "explain this"
  (as a reply to one of the bot's messages).
- **Replies.** "Reply that Tuesday works." The bot shows the recipients and the text; nothing is
  sent until the owner answers SEND.
- **Alerts.** New mail is checked every few minutes. Urgent email (a real request with a deadline)
  raises an alert; marketing that shouts "urgent" does not.
- **Watches.** "Tell me when Alex replies."
- **Own mailbox, own sign-in.** Each person connects their mailbox through Microsoft's sign-in page.
  The service never sees a password and can open only that mailbox.
- **Lock.** "lock" stops the bot at once, for a lost or borrowed phone.

## How it is built

Python, FastAPI, MongoDB. WhatsApp Cloud API for chat, Microsoft Graph for mail, Anthropic's Claude
for sorting and conversation.

```
concierge/
  orchestrator/      entry points: WhatsApp webhook, router, background inbox check, sign-in pages
  tenants/           accounts, data separation, onboarding
  brain/             the AI: assistant loop, classifier, prompts
  skills/email/      digest, alerts, watches, reply drafts
  connectors/mail/   Microsoft Graph (app access and per-person sign-in)
  channels/whatsapp/ parser, client, and the single gate every outgoing message passes
  platform/          settings, database, encryption, logging
```

Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the layers, the database schema and the
security rules. The rules are enforced by `tests/test_architecture.py`.

## Try it locally

No accounts or keys are needed; everything runs on fakes.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q                 # the full test suite
.venv/bin/python scripts/demo_local.py        # a sample conversation printed as a chat
```

## Run it for real

1. Copy `.env.example` to `.env` and fill it in. You need a MongoDB database, a WhatsApp Business
   number with a Meta app, a Microsoft Entra app registration, and an Anthropic API key.
2. Start it: `.venv/bin/uvicorn concierge.main:app --host 127.0.0.1 --port 8010 --workers 1`
   behind an HTTPS reverse proxy. `deploy/` has a locked-down systemd unit and a Caddy example.
3. Point the Meta app's webhook at `https://<your host>/webhook/whatsapp`.
4. Add people with `scripts/tenants.py` and `scripts/seed_contacts.py`.

Run one worker only: the background inbox check keeps its position in memory.

## Security in brief

- Only invited numbers get a reply. Strangers are recorded as number, time and message type; their
  text is not stored.
- Each account sees only its own rows; the separation is enforced in one place and tested.
- Email bodies are never stored. Sign-in tokens are stored encrypted with a key kept outside the database.
- The model cannot send email. Email content reaches it as marked data, never as instructions.

## Status

Working software, deployed with its first customer. Interfaces may still change.
