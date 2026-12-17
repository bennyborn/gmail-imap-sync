# GMail IMAP Sync

A small Docker container that imports new emails from an IMAP mailbox into Gmail – a
replacement for Gmail's discontinued *"Check mail from other accounts"* (POP3) feature.

How it works:

- **Instant delivery:** the container keeps a permanent IMAP connection to one folder
  (`INBOX` by default, like POP; set `IMAP_FOLDER` to change it) and uses
  **IMAP IDLE**, so new mail shows up in Gmail within seconds. A poll every
  `SYNC_INTERVAL` seconds is a safety net (and covers servers without IDLE).
- **The source mailbox is never modified.** It is opened read-only: nothing is
  deleted, moved or marked as read. The source stays your complete archive.
- **Delivered like normal mail:** messages are imported with the Gmail API
  (`users.messages.import`), so **Gmail's spam filter and your own Gmail filters run**,
  calendar invitations are processed, and the mails show up unread in the inbox – like
  the old POP import.
- **No duplicates, no lost mails:** the last imported UID is stored in a Docker
  volume, and before each import Gmail is asked whether a mail with the same
  `Message-ID` already exists (including spam and trash). Restarts, crashes, network
  outages or the old POP fetch running in parallel don't create duplicates. After an
  outage everything that arrived in the meantime is imported.
- **Hardened:** TLS certificates are verified, the container runs as non-root with a
  read-only filesystem and no capabilities, and the Gmail token can only *add* mails,
  read them for the duplicate check, and manage labels. It cannot delete anything.

> [!NOTE]
> On first start only mails **arriving from then on** are imported – when switching
> from the POP import, the older ones are already in Gmail. To import older mails
> anyway, set `INITIAL_SYNC_SINCE` (mails already in Gmail are skipped).

---

## 1. Google Cloud setup (one time)

The Gmail API needs an OAuth client in a Google Cloud project. The project is free;
no billing account is needed.

1. **Create project** – <https://console.cloud.google.com/projectcreate>
   - Project name: `gmail-imap-sync`, organisation: *No organisation* → **Create**.
   - Make sure this project is selected in the top bar for all following steps.
2. **Enable the Gmail API** – *APIs & Services → Library →* search **Gmail API** →
   **Enable**.
3. **Configure the consent screen** – *Google Auth Platform → Overview →*
   **Get started**
   - App name: `gmail-imap-sync`, user support email: your Gmail address
   - Audience: **External** (*Internal* is only available for Google Workspace
     accounts, not for @gmail.com)
   - Contact email: your Gmail address
   - Accept the *Google API Services User Data Policy* → **Create**
4. **Add the scopes** – *Google Auth Platform → Data access →*
   **Add or remove scopes** → *Manually add scopes* → paste:
   ```
   https://www.googleapis.com/auth/gmail.insert,https://www.googleapis.com/auth/gmail.readonly,https://www.googleapis.com/auth/gmail.labels
   ```
   **Add to table** → **Update** → **Save**.

   | Scope | Why |
   |---|---|
   | `gmail.insert` | import mails |
   | `gmail.readonly` | duplicate check (search by Message-ID) |
   | `gmail.labels` | only for the optional `GMAIL_LABEL` |
5. **Create the OAuth client** – *Google Auth Platform → Clients →* **Create client**
   - Application type: **Desktop app**, name: `gmail-imap-sync` → **Create**
   - Copy **Client ID** and **Client secret** into `.env` (`GOOGLE_CLIENT_ID`,
     `GOOGLE_CLIENT_SECRET`). The secret is shown only once (download the JSON if you
     want a backup).
6. **Add yourself as test user** – *Google Auth Platform → Audience → Test users →*
   **Add users** → your Gmail address → **Save**.
7. **Publish the app** – *Google Auth Platform → Audience →* **Publish app**
   (status *In production*).

> [!WARNING]
> While the app is in *Testing* status, Google expires the refresh token
> **after 7 days** and the sync stops (the container turns *unhealthy*, logs show
> `token refresh rejected`). For a permanent setup the app must be *In production*.
> Publishing requires a home page and privacy policy link on the *Branding* page
> (*Google Auth Platform → Branding*, plus the domain under *Authorised domains*).
> No Google verification is needed for private use: during authorisation you
> see "Google hasn't verified this app" → *Advanced* → *Go to gmail-imap-sync*.
> After publishing, run the authorisation (step 3 below) once more.

## 2. Configuration

Copy the template and fill in your values (`chmod 600`, the file contains passwords):

```bash
cp .env.example .env
chmod 600 .env
```

[`.env.example`](.env.example) lists every setting with a short explanation. Required are
`IMAP_HOST`, `IMAP_USER`, `IMAP_PASS`, `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`;
`GMAIL_USER` is optional but recommended as a safety check. `.env` is listed in
`.gitignore` and is never committed.

## 3. Authorise Gmail access

```bash
docker compose build
docker compose run --rm gmail-imap-sync auth-url
```

Open the printed URL, log in with the Gmail account and allow all three permissions.
The browser then lands on an error page at `http://127.0.0.1:8765/?state=...&code=...`.
That is expected. Copy the **complete URL** from the address bar and run:

```bash
docker compose run --rm gmail-imap-sync auth-code 'http://127.0.0.1:8765/?state=...&code=...'
```

It prints `OK - authorised for Gmail account ...`. The refresh token is stored in the
Docker volume (`/data/token.json`), not in `.env`.

## 4. Start

```bash
docker compose up -d
docker compose logs -f
docker compose ps        # STATUS shows (healthy) after the first successful sync
```

### Migrating from Gmail's POP import

1. Start the container while the POP import is still active and check the logs.
   Mails POP already fetched are skipped (`already in Gmail, skipped`).
2. Once mails arrive through the container, remove the POP account in Gmail:
   *Settings → Accounts and Import → Check mail from other accounts → delete*.

## Multiple accounts

Use one `.env` file and one **Compose project** per source account. The project name
(`-p`) keeps containers and state volumes apart:

```bash
docker compose -p sync-account1 --env-file .env.account1 run --rm gmail-imap-sync auth-url
docker compose -p sync-account1 --env-file .env.account1 up -d

docker compose -p sync-account2 --env-file .env.account2 run --rm gmail-imap-sync auth-url
docker compose -p sync-account2 --env-file .env.account2 up -d
```

Several projects can share one Google Cloud OAuth client.

> **Always pass `-p` and `--env-file`** – also for `auth-code`, `logs`, `restart`,
> `down` and the commands in the table below. Without `-p` the command falls back to the
> default project (the folder name) and its volume, so it would act on the wrong instance
> or overwrite that instance's `token.json` and `state.json`. Setting `GMAIL_USER` in each
> `.env` makes the daemon refuse to start if a token ends up in the wrong volume.

## Operations

With several instances, add `-p <project> --env-file <file>` to every `docker compose`
command below (see [Multiple accounts](#multiple-accounts)).

| Situation | What happens / what to do |
|---|---|
| Network or server outage | reconnects with backoff (5 s … 5 min), then imports everything that arrived meanwhile |
| Gmail rejects a single mail (e.g. too large) | retried 3×, then skipped and logged as `GIVING UP`. The mail stays on the source server; details in `/data/state.json` → `skipped` |
| `Gmail authorisation problem` in logs | token expired or revoked → repeat step 3, then `docker compose restart` |
| Container `unhealthy` | no successful sync for more than `3 × SYNC_INTERVAL + 2 min` (min. 5 min) → check logs |
| Start over / re-import | `docker compose down`, delete the volume (`docker volume rm <project>_data`), then repeat step 3. Duplicates are still prevented by the Message-ID check |

## License

[MIT](LICENSE)
