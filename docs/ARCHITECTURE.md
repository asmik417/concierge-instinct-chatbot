# Concierge Instinct: architecture

How the service is built. The rules in sections 2 and 4 are checked by `tests/test_architecture.py`.

## 1. What it is

One service runs a separate concierge for each person, on WhatsApp, working on that person's own mailbox.

| Word | Meaning | Stored in |
|---|---|---|
| org | A company: its email domains and Microsoft tenant | `orgs` |
| account | One person's concierge: that person, their mailbox, their data | `tenants` |
| contact | A WhatsApp number allowed to talk to an account's bot | `contacts` |
| bot | The running form of an account: its database view, mailbox, sender, settings (`Deps`) | memory |

One process (uvicorn, one worker) behind an HTTPS reverse proxy. One MongoDB database. Outside
systems: Meta WhatsApp Cloud API, Microsoft Graph, Microsoft Entra (sign-in), Anthropic.

**Two WhatsApp numbers are supported, with different rules:**

| Number | For | How messages travel |
|---|---|---|
| The principal's number (`WA_PHONE_NUMBER_ID`) | One person only, for example a managing director. Exactly one account. | Meta -> the webhook; the service sends to Meta itself |
| The staff number (`EMPLOYEE_PHONE_NUMBER_ID`), optional | Every other person's concierge | A front-desk bot that owns that number forwards messages over a local bridge and sends the replies |

The second number is optional. `tenants/numbers.py` holds the rule.

## 2. Folders and layers

```
concierge/
  main.py            builds the platform, starts the web app and the background check
  orchestrator/      entry points: webhook.py (from Meta), internal.py (from the front-desk bot), ingest.py (shared
                     intake), router.py, watcher.py, connect.py (sign-in pages), health.py
  tenants/           registry.py (accounts -> bots), scoped_db.py (data separation), numbers.py (which
                     account may be on which number), onboarding.py (invite, link, sign-in), people.py (allowlist)
  brain/             assistant.py (tool loop), classifier.py, prompts.py, claude.py, pricing.py
  skills/email/      digest, alerts, watches, drafts, vip, refs, time_range, urgency, tools.py
  skills/language/   lessons.py (which words, progress), tools.py, words_en.txt (the built-in 500 words)
  connectors/mail/   outlook.py (Graph), outlook_auth.py (app access), outlook_login.py (a person's sign-in)
  channels/whatsapp/ parser.py, client.py, sender.py (the only send path)
  platform/          config.py, db.py, deps.py, crypto.py, logging_setup.py, timeutil.py
  custom/            features for one org only (empty)
scripts/             run on the server by an admin
tests/               everything runs on fakes; no test touches a real service
```

A layer may import only from the layers listed for it:

| Layer | May import |
|---|---|
| platform | nothing |
| connectors | platform |
| channels | platform, tenants (allowlist check only) |
| brain | platform, channels, skills |
| skills | platform, connectors, brain |
| tenants | platform, connectors, channels, brain |
| orchestrator | platform, channels, brain, skills, tenants |

Where new things go: a new mailbox provider is a file in `connectors/mail/` plus a branch in
`registry.build_mailbox`; a new capability is a folder in `skills/`; a new chat app is a folder in
`channels/`; something for one org only goes in `custom/<org>/`.

## 3. Data: one database, fifteen collections

Platform level (reached only by `tenants/`, `main.py` and the three orchestrator files `connect.py`,
`internal.py`, `health.py`):

**`orgs`**: `slug` (unique), `name`, `active`, `domains[]`, `ms_tenant_id`, `wa_phone_number_id`, `created_at`, `updated_at`

**`tenants`** (accounts): `slug` (unique), `name`, `active`, `org`, `owner_email`, `wa_phone_number_id`,
`mailboxes[]`, `settings{}` (overrides from a fixed list), `locked`, `locked_at`, `locked_by`, `rev`, `created_at`, `updated_at`
- `mailboxes[]` item: `provider` ("outlook"), `address`, and for a person's own sign-in also
  `auth` ("delegated"), `ms_tenant_id`, `token_enc` (encrypted), `status` ("ok" / "reconnect"), `connected_at`

**`connect_links`**: `token_hash` (unique), `tenant_id`, `wa_id`, `status`, `state`, `browser_hash`,
`flow_enc` (encrypted), `created_at`, `expires_at`. Deleted by the database one hour after expiry.

Account level. Every row carries `tenant_id`; bots reach these only through `ScopedDB`:

| Collection | Fields | Unique | Kept |
|---|---|---|---|
| `contacts` | name, roles[], wa_id, email, active, last_inbound_at, last_digest_until, created_at, updated_at | tenant + wa_id | forever |
| `wa_messages` | wamid, direction, phone_number_id, wa_from / wa_to, contact_id, allowed, kind, text, context_wamid, cta, buttons, email_graph_id, request_id, status, status_history[], meta_timestamp, created_at, updated_at | wamid | 90 days |
| `email_index` | graph_id, ref, internet_message_id, conversation_id, folder, from_name, from_address, md_in_to, subject, received_at, web_link, has_attachments, graph_importance, category, category_source, ai_category, reason, urgent, deadline, agent_run_id, prompt_version, classified_at, shown_to_md_at, created_at, updated_at | tenant + graph_id | 1 year |
| `agent_runs` | request_id, purpose, model, effort, prompt_version, email_graph_ids[], sent_full_body, tool_calls[], stop_reason, usage{}, cost_usd, status, error, started_at, duration_ms, created_at | | forever |
| `drafts` | status, kind (reply / reply_all / new), requested_by, request_id, in_reply_to_graph_id, to[], cc[], external_recipients[], subject, body, attachments[] (which file on which email; never the content), history[], confirm_wamid, confirmed_at, sent_at, error, expires_at, created_at, updated_at | | 90 days |
| `alerts` | kind (urgent / watch), graph_id, ref, from_name, from_address, subject, received_at, web_link, category, vip, reason, deadline, watch_id, watch_note, contact_id, delivery, wa_status, sent_at, created_at | tenant + graph_id | 1 year |
| `watches` | contact_id, sender_words[], conversation_id, thread_subject, note, active, expires_at, fired_at, fired_graph_id, cancelled_at, created_at | | forever |
| `vip_senders` | match (email / domain), value, label, active, added_by, created_at, updated_at | tenant + match + value | forever |
| `lesson_words` | n, english, translation, theme, created_at (only if the account has its own list; otherwise the built-in file is used) | tenant + n | forever |
| `lesson_progress` | contact_id, n, english, taught_at, taught_on (local date), revised_at | tenant + contact + n | forever |
| `email_templates` | key, name, subject, body, shared (true = the company's, read-only in chat), created_by, created_at, updated_at | tenant + key | forever |
| `admin_audit` | unused | | |

Not stored anywhere: email bodies, email previews, passwords, Microsoft sign-in codes, the text of
messages from people who are not contacts. Stored only encrypted: Microsoft sign-in tokens.

## 4. Security rules

**Who may talk to a bot**
1. A message is processed only if Meta's signature on it is valid.
2. Only an active contact of an account gets a reply. Everyone else is recorded as number, time and
   message type, and never answered.
3. Every outgoing WhatsApp message goes through `channels/whatsapp/sender.py`, which checks the
   allowlist and the 24-hour window again before sending. Nothing else calls Meta. On the employee
   number the message is handed to the front-desk bot, the only sender there.

*The MD's number holds exactly one account. Employees are only ever placed on the employee number,
and the bridge from the front-desk bot cannot reach the MD's account.*

**Whose data a bot can see**

4. A bot holds a `ScopedDB`. It stamps `tenant_id` on every write and adds it to every read, update
   and delete. Skills, the brain, channels and connectors never see the real database or the
   registry collections.
5. Every collection is declared account-level or platform-level in `platform/db.py`.
6. An account's settings can override only the listed behaviour settings, never a secret or a limit.

*An account without the `email` service gets no email tool, no email command and no mailbox check: the
router, the assistant's tool list and the inbox watcher each test the service in code. The model is told
email is off, but nothing depends on it obeying.*

**Mailboxes**

*A locked account reads no mail and shows nothing; a person's own sign-in is deleted on lock.*

7. Passwords are never asked for, typed into chat, or stored.
8. A person joins only by invitation naming their WhatsApp number and work email, and the Microsoft
   sign-in is accepted only for that exact email, in the org's Microsoft tenant and domain.
9. Sign-in links are one-time, expire in 15 minutes, and are stored only as a hash.
10. Sign-in tokens are stored encrypted with a key that exists only in `.env`, and are bound to their
    account. Without that key no link is offered.
11. The model cannot send email. It can only prepare a draft; the send happens when the person's own
    message is SEND, matched in code. Recipients are computed in code from the original email.
    For a new email (not a reply) the model names the addresses, and code accepts an address only if
    it is in the person's own chat messages of the last 24 hours, or it is the sender of a
    non-promotional, non-suspicious email in that mailbox's index whom the person named in those
    messages; anything else is refused. Outside-company recipients are flagged and get no Send button.
    A template is text only: it never holds recipients, and a draft that still has an unfilled blank
    is refused. An attachment is always a file already on an email in that mailbox; the preview names
    the file and the email it comes from, and the content is fetched at SEND and never stored.

**The model**

12. Email content reaches the model only as escaped data inside a marked block, never as instructions.
13. Tool inputs are validated in code. A full email body is sent to the model only when the person
    asks about that email, and every such call is recorded.
14. VIP status, urgency rules, quiet hours, caps and the allowlist are code, not model decisions.

**Operations**

15. The service runs as its own unprivileged user in a confined systemd unit and cannot read `/home`.
16. Secrets live in `.env` (readable by that user only) as secret-typed settings and are redacted from logs. Tokens, codes, links
    and cookies are never logged.
17. `/internal/*` answers only callers on the same machine that present the shared secret.
18. The sign-in pages carry no scripts and forbid caching, framing and referrers.
