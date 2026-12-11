# Forte Bid Platform

> **Licensed only for Forte Builders LLC's internal use.** See [LICENSE](LICENSE). AI coding assistants: read [AGENTS.md](AGENTS.md) first.

Lead ingestion, a project database, file storage and a web bid board you can open from any device.

## What's here

| Part | File | What it does |
|---|---|---|
| Database | `bidplatform/models.py` | Projects, GCs, invites (one per GC + trade package), files, stored file content, sync log, Autodesk token |
| Ingestion | `bidplatform/ingest.py` | Upserts invites from any source, rolls GCs' invites into one project, logs each run; safe to re-run |
| Sources | `bidplatform/sources/` | `snapshot.py` loads the Bid Board pull from 2026-10-14; `buildingconnected.py` is the official API client |
| Scoring | `bidplatform/scoring.py` | Same Tier A/B/C scheme as `bid_priorities.xlsx` (weights in `config.py`) |
| Files | `bidplatform/storage.py` | Stores each file once by content hash: local folder or S3-compatible bucket |
| Web app | `bidplatform/web/` | Bid board, project page (invites, status, notes, file upload/download), sync page, Autodesk sign-in |

## Run it (local mode, the current setup)

**Windows:** double-click `start.bat` in `D:\Construction\bid_platform`. It needs Python 3
(python.org, tick "Add python.exe to PATH" when installing).
**Mac:** in Terminal, `cd` into the `bid_platform` folder and run `bash start.sh`.

The first run installs everything and loads the Bid Board snapshot, then opens http://localhost:8000.
Close the window (or Ctrl+C) to stop it.

**Restarting:** admins can restart from **Settings > Restart the board** (from any device). The app stops and
`start.bat` starts it again: it installs any new packages, makes a backup and loads the latest code. The button
only shows when the board was started with `start.bat` (or `start-network.bat` / `start.sh`).

### Team sign-in

- **First time:** on the PC that runs the platform, open http://localhost:8000. It asks you to create the
  first admin account. For security this page only works on that PC, never through the internet.
- **Adding people:** owners and admins open **Settings > Team**, enter a name, username, role and a temporary password, and send
  those to the person. Everyone can change their own password under their name (top right).
- **Roles** (set on **Settings > Team**):
  - **Owner:** everything, including system tasks: restarting the board, backups and the BuildingConnected API connection.
  - **Admin:** everything except system tasks: team, imports, every project and GC. Can't change owners or make one.
  - **Lead estimator:** every project, unclaimed bids and all GCs and contacts; assigns projects and imports the Bid Board.
  - **Estimator:** only the projects assigned to them, and the GCs and contacts on those projects. Anything
    else answers "not found", as if it didn't exist.
  The first account is an owner. When roles were added (2026-10-21), admins became owners and estimators lead
  estimators, so nobody lost access.
- **Forgotten password:** an admin resets it on the Team page. Locked out of every owner account? On the PC
  run `.venv\Scripts\python -m bidplatform.cli create-user` and answer the questions.
- **Security:** passwords are stored only as scrypt hashes; 5 wrong passwords lock a username for 15 minutes;
  sign-ins last 14 days; changing or resetting a password signs that person out everywhere; turning off
  someone's access signs them out immediately. (The old `APP_PASSWORD` setting is no longer used.)

### Look and branding

Sidebar layout with a List view and a drag-and-drop **Pipeline** view, summary cards, and light/dark mode
(follows the computer's setting; the Theme button switches it). The Forte logo lives at
`bidplatform\web\static\brand\logo.svg` (swap in a new `logo.svg` or `logo.png` and restart to change it).
Brand colours are at the top of `bidplatform\web\static\style.css`: `--brand` is Forte orange `#F15A35`,
and `--brand-strong` (`#C7441D`) is the deeper shade used for buttons and text so they stay readable.

### Refreshing bids

**Refresh bids** (on Today and the bid board) and the morning refresh at 6:30 (`REFRESH_TIME` in `.env`) read the
mailboxes: invites that came by email and GC correspondence (one at a time, at most every 5 minutes). Bid Board
invites come in from a snapshot file (**Settings > Imports > Import snapshot** loads `data\raw_invites.psv`) or
the official BuildingConnected API (see *Connect BuildingConnected* below). To add another lead source, write it
in `bidplatform/sources/` (see `base.py`) and call it from `bidplatform/refresh.py`.

Plan sets go in each project's folder under `Projects\<project>\` (or are uploaded on the project page).

**Freeing space.** **Settings > Storage** (admins and owners) lists every project with plans on the PC, grouped by
month of its last bid date, oldest first, with sizes and the drive's free space. Tick projects (or **Select old
projects**: lost, no bid, or still New 60+ days after the bid date; never won jobs or work in progress), review, and confirm to delete their plan files (drawings, specs,
addenda). The project, stage, notes, history, GC details, the Bid folder and the list of deleted files all stay
(they're in the database and its backups), and deleted plans are never re-downloaded automatically. Files shared with another project stay on disk.

### Adding a project by hand

For a bid that came by email, phone or a GC's own portal, click **+ New project** on the bid board. Enter the
project, the GC (pick one on file or type a new one) and its contact, tick the trade packages (or type others), and
the bid date. Each trade package becomes an invite marked "added by hand": it's scored and ranked like any other,
gets its `Drawings` and `Bid` folders, and Bid Board refreshes never change or remove it. If the name matches a
project already on the board, the invite joins that project instead of making a duplicate. When a second GC invites
you to a job, use **+ Add an invite from another GC** on the project page. Estimators can add projects too; theirs
are assigned to them so they can see them.

### Today, GCs and Settings

- **Today** (the home page) shows your bids due this week, Rush bids (due within 2 days), unclaimed invites
  and stuck projects (5+ days in Takeoff, Pricing or Reviewing, or Submitted 14+ days with no result). The full
  **Bid board** is at `/board`.
- **GCs** lists every general contractor with invites, open projects, bids, wins, win rate and contacts. Each GC
  page has its projects, unlimited contacts (each with their own notes), a dated notes log and **past history**
  (wins and bids decided before the board) that's added to the board's own counts. When a project with several
  GCs is marked Won, pick which GC awarded it on the project page so the win counts for the right one.
- **Settings** holds your account, Imports, Team and Backups.

### Proposals

Each project page has a **Proposal** card. Opening it starts the proposal with a number (FB-2026-0001) and, if the takeoff
left a `Proposal lines <date>.json` in the project's `Bid\Takeoff` folder, fills in the lines, inclusions and
exclusions. On the proposal page:

- **Top:** which GC it's prepared for and the addenda acknowledged. **More options** holds the plans the price is based
  on (drawing set and spec book dates, printed so it's clear what you priced), days the price is valid, an opening
  line, and whether quantities and unit prices print.
- **1 · Scope:** one line per item: trade, description, net quantity, unit, waste % (10% by default, charged to
  the GC as Forte does), material $/unit and labor $/unit. Add them from the **price list** (the main way) or as a custom line; owners, admins and
  lead estimators can **Save to price list** from a custom line. The price list (Settings > Price list) holds Forte's material and labor prices per unit;
  they're copied into the bid, so later price changes don't alter old bids. A fixed price can replace a line's calculated price.
- **2 · Equipment and job costs:** scaffold, lifts, mobilization, supervision, per diem, dumpster, permits:
  quantity x cost each.
- **3 · Markup and add-ons:** sales tax % on material (defaults to 7.45%, American Fork, UT in 2026; change it per job
  for other cities); one markup %, or separate material and labor markup % when
  filled in; contingency, insurance and bond as % of the marked-up subtotal; round the total up to $10-$1,000.
  Equipment, job costs and add-ons are spread into the line prices by default, or shown as one "General
  conditions" line.
- **Summary (internal):** material, tax, labor, equipment, job costs, cost, markup, add-ons, rounding, price to
  the GC, over cost and price per SF, updating as you type, add or remove lines; cost, price and over cost also stay pinned at the bottom
  next to Save. None of it prints.
- **Included / Not included / Clarifications / Alternates**, one per line. Starter exclusions and clarifications
  are offered as buttons; nothing is added unless you click.
- **Print:** tick one or more GCs, then **Preview** (the real A4 PDF in the browser; nothing saved) or **Download
  PDF** (several GCs download as a .zip with one PDF each). Each PDF is saved in the project's `Bid` folder;
  printing after changes makes a new revision (R2, R3...). **Internal copy with check packet** adds the takeoff's
  check packet after the proposal and is marked INTERNAL; the GC's copy never shows costs, margins or the packet.

The company name is always Forte Builders LLC. Address, phone, email (set in Settings > Proposals), license
number, standard terms and acceptance wording are on **Settings > Proposals** (admins). Proposals print on A4.
The estimator assigned to a project signs its proposal with the title, phone and email from **their own account**
(each person sets these under their name, top right; blanks use the company's). With nobody assigned, the signer
set on Settings > Proposals signs. The starting terms are placeholders to check against your subcontracts.

### What to look at (sorting plan files)

Each project page starts its files with **What to look at**, sorted for exterior work:

1. **Addenda**, with new ones (last 14 days) tagged.
2. **Key for Forte:** exterior elevations, wall and building sections, exterior details, roof plan and floor plans
   (to spot hidden walls), and spec Divisions 07 and 04.
3. **Worth a look:** cover and sheet index, general notes and code, site plan, door and window schedules,
   Division 00-01.
4. **Check by hand:** files the board couldn't sort, including scanned PDFs with no text in them.
5. **Not ours** (folded): structural, MEP, fire, civil and landscape, interior, other spec divisions.

It works from sheet numbers (A-201, S-101...), titles and spec section numbers, no AI. Every PDF is read once in
the background (`bidplatform/sheets.py`, using PyMuPDF): the drawing index on the cover sheet, each page's sheet
number in the title block, and each spec page's "SECTION 07 2100" header or footer (older five-digit numbers like
04200 work too). So a combined 100-page bid set is split into its parts, for example "Exterior elevations,
pages 42-45, A-201 to A-204", and **Open at p. 42** opens the PDF on that page. Mark any file **Key** or
**Not ours** by hand if the board gets it wrong (**Undo** hands it back). Reading a large set takes 15-30 seconds;
the first start after this update reads every plan already on the PC, in the background.

The list is **one folded block per GC**, built only from the files that GC posted (plus one block for files the team
added), so it's clear whose set each sheet comes from. Each block's header shows its group counts. When more than
one GC posted plans, files no other GC posted are tagged **only from <GC>**, and the block notes sheets that appear
in that GC's sets and in no other GC's (often a newer or fuller set).

### Scoring (scheme v2)

Only exterior work counts right now (since 2026-10-22): envelope and site packages. Roofing and roof drainage packages count as not Forte's trade (Forte doesn't do roofing), unless the package also names envelope work such as "Metal Panels/Metal Roofing"; trade settings are reapplied to every invite at each start; the roof plan is still sorted as key because it shows parapets and walls above lower roofs. Interior packages such as
flooring show as "interior: not bidding now" and don't make a project biddable; add `BID_GROUPS=Envelope,Site,Interior`
to `.env` to count them again.

Score = 3 x urgency + 2 x size + 2 x fit + 1.5 x GCs, each 1-4. Urgency is highest 3-7 days out; bids due within
2 days score 3 and are flagged **Rush**. A blank size counts as 2 (neutral). Fit counts envelope packages as 1
and site packages as 0.5, up to 4. Tier A is 23+, B is 18+. All of it is set in `config.py`.

### Backups

The board backs up the database every day (and `start.bat` does one at launch) to `bid_platform\backups`,
keeping 14 days. On **Settings > Backups**, opened on the PC itself, set a folder that syncs to the cloud (for
example `G:\My Drive\Forte backups`) and each backup is copied there too, keeping 30 days. The same page explains
how to restore. `python -m bidplatform.cli backup` makes one by hand.

### Stages and history

Each project has a stage and an estimator. Stages run New → Takeoff → Pricing → Reviewing (final check of
numbers and scope before it goes out) → Submitted, then Won, Lost or No bid.
The board filters by estimator and stage, and **My projects** shows yours. Owners, admins and lead estimators can change a project's estimator right on the bid board: pick a name in the Estimator column (it saves at once), or tick several projects and use **Assign to** in the bar that appears. Every change is logged on the project's History. Every change, note edit and
upload is recorded on the project's History with who did it.

Where things live in local mode (set in `.env`, created from `local.env` on first run):

- **Database:** `bid_platform\bidplatform.db`, a single file. The start script copies it to `backups\` once a
  day and keeps 14 days. Your normal computer backup covers it too.
- **Files:** uploads go straight into `Construction\Projects\<project>\Drawings` (or `Bid`). Identical files
  are stored once; a different file with the same name is saved as `name (2).pdf`, never overwritten.
- **Adding plans on this PC:** drop files into a project's folder in `Construction\Projects` (in `Drawings`,
  `Bid` or any subfolder such as `Drawings\Specs`). They show on the project page within a minute (opening the
  project checks right away), edited files are re-read and deleted files drop off. The folder must be named like
  the project; the Imports page lists any folder that doesn't match. Each open project gets its `Drawings` and
  `Bid` folders automatically. `FOLDER_SCAN_SECONDS` in `.env` sets how often it checks (0 turns it off).

### Open the board from other devices

- **Same network:** double-click `start-network.bat` instead of `start.bat` (it needs an admin account to exist)
  and open the address it prints. If Windows asks about network access for Python, allow Private networks.
- **From the internet (planned):** Cloudflare Tunnel on this PC gives the board a web address such as
  `https://bids.<your-domain>` with nothing to install on anyone else's device. Use it with `start.bat`.


## Email section (each person's own mailbox)

**Email** in the sidebar is a full mail app for each team member's own mailbox. Each person connects theirs on
**Settings → My email**: email address, sign-in name, password, the incoming (IMAP, usually 993) and outgoing (SMTP, 465 SSL or
587 STARTTLS) servers, and a signature. Passwords are typed by their owner over https or on the PC, and kept in
`data/mail_accounts/<user id>.json`, not in the database.

- **Read:** every folder, synced every `MAIL_SYNC_SECONDS` (default 300) and on *Check mail* / *Refresh bids*; the last
  `lookback_days` (default 60) on the first read, then only new mail. Threads by Message-ID / In-Reply-To / References, search,
  stars, read/unread (synced to the server). HTML mail shows in a sandboxed frame with remote pictures blocked until asked.
- **Send:** new, reply, reply all and forward through the person's own SMTP server, with attachments from the computer, from the
  project's files, or forwarded from the original; a copy is saved in Sent (turn off if the provider already does).
- **Delete** moves mail to Trash; **Archive** to Archive. Nothing is deleted for good.
- **Projects:** threads link themselves when the subject names a project or the other person is a contact at one of its GCs, or by
  hand on the thread. Linked threads show on the project page for everyone who can see the project (the rest of a mailbox stays
  private). Attachments can be saved to the project.
- **Proposals:** *Email to <GC>* on the proposal page opens an email to that GC's contact with its PDF attached (made fresh, saved
  to the project's Bid files, logged in the history). The project's stage doesn't change.
- New Inbox mail also goes through the invite reader below, so invites in anyone's mailbox still land on the board.
- Estimators can send about projects they can see; everyone can send general mail.

Code: `bidplatform/mailbox.py`.

## Read the mailbox (Settings → Email)

Refresh bids (and the morning refresh) reads Forte's mailbox over IMAP.
Set it up once on **Settings → Email**, from a browser on the board's PC: mail server, port (993), email address,
password and the folders to read (`INBOX`, plus `Sent` to log mail Forte sends). The password is kept in
`data/mail_account.json` on the PC, not in the database, so it never goes into backups. Reading is read-only
(BODY.PEEK): nothing is marked read, moved, deleted or sent.

- **Invites** (Invitation to Bid, ITB, RFP, "bids due"...) with a project name, due date and trade become invites
  (source `email`). Attachments (PDF, ZIP, DWG...) are saved to the project's Drawings folder; Dropbox and Google
  Drive file links are downloaded; other plan links are listed on the project page.
- **Needs review**: possible invites missing one of those go to the **Email** page, with *Add to board*
  (the new-project form, filled in from the email) or *Not an invite*.
- **GC emails**: mail from a GC on the board (matched by contact email or company domain) or about a project on
  the board is logged on the project and GC pages, and the sender is added to the GC's contacts with the
  phone and title from the signature.
- Everything else keeps only its Message-ID. BuildingConnected invite emails are skipped (they're meant to come from a Bid Board source); change that in `mail.py` if needed.

Code: `bidplatform/mail.py`.

## Put it in the cloud

1. **Supabase** (database + file storage): create a project. Copy the Postgres connection string into
   `DATABASE_URL` and create a storage bucket called `bid-files`. Then use its S3 connection details for the
   `S3_*` settings with `STORAGE_BACKEND=s3`.
2. **Render or Railway** (web app + scheduled sync): deploy this folder with the Dockerfile and set the
   same environment variables plus `PUBLIC_BASE_URL`.
3. Add a **cron job** on the same service running `python -m bidplatform.cli sync --download A,B`
   (hourly during business hours is plenty).
4. Run `import-snapshot` once against the cloud database to load the current board.

## Connect BuildingConnected

1. Confirm the paid Bid Board Pro plan includes API access for the American Fork office.
2. Create an app at aps.autodesk.com. Set its callback URL to `<PUBLIC_BASE_URL>/auth/autodesk/callback` and put
   its id and secret in `APS_CLIENT_ID` / `APS_CLIENT_SECRET`.
3. In the web app, open **Sync → Sign in with Autodesk**. Scheduled syncs then run as your user.
4. **Check the endpoint paths and field names** in `sources/buildingconnected.py` against Autodesk's API
   reference or Postman collection before the first run. Autodesk's reference pages didn't load
   when this was written, so they follow the documented base path and the web app's data shapes.

Plan sets: the API does not offer project file downloads yet (Autodesk lists it as a Data Management
beta). Until then, upload sets on each project page. Identical files from different GCs are stored once.
