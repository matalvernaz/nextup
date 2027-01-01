# nextup

Ask a Jellyfin server for a film, a series, some music or a book — and be told
what to play next from what it already holds.

Nextup is one small companion service between a Jellyfin server and the media
tools a household already runs. It does not keep a second library, it is not a
media server, and it has no accounts of its own: everybody signs in as
themselves, with the Jellyfin username and password they already use.

[Service responsibilities](docs/SERVICE_BOUNDARIES.md) explains how Nextup,
Jellyfin, Listenarr and the other media tools fit together, including the
Nextread compatibility routes.

## Getting it running

You need Docker and a Jellyfin server. Nothing else is required to start.

```sh
curl -O https://raw.githubusercontent.com/matalvernaz/nextup/master/compose.yaml
docker compose up -d
```

Open `http://<that machine>:8099` and it will ask you two things:

1. **Where Jellyfin is, and a Jellyfin administrator's username and password.**
   Nextup asks Jellyfin for a credential of its own and keeps that. You do not
   need to create an API key, and your password is not stored.
2. **Which of Radarr, Sonarr, Listenarr and buskarr you run** — a URL and a
   key each, with a Test button. Once one answers, its quality profiles are
   listed *from that server*, so there is no number to go and find. Connect
   none of them and Nextup still recommends what to play next from what
   Jellyfin already holds. The page links to the install guide of each one you
   have not connected.

That is the whole of it. Everybody else in the household signs in with their
own Jellyfin username and password; Nextup has no accounts of its own.

Put HTTPS in front of it before letting it out of your own network. Signing in
sends a Jellyfin password, and over plain HTTP that crosses the network as
typed — the page says so when it is not encrypted.

### If you do not have Jellyfin yet

`compose.jellyfin.yaml` adds a Jellyfin server to the same install. Save it as
`compose.override.yaml`, which Docker Compose reads by itself, and say where
your media is:

```sh
curl -O https://raw.githubusercontent.com/matalvernaz/nextup/master/compose.yaml
curl -o compose.override.yaml https://raw.githubusercontent.com/matalvernaz/nextup/master/compose.jellyfin.yaml
echo "MEDIA_DIR=/path/to/your/media" >> .env
docker compose up -d
```

Open Jellyfin first, at `http://<that machine>:8096`. Make your account and add
your libraries; your media is under `/media`. Then open Nextup at
`http://<that machine>:8099` and sign in with that same account. It already
knows where Jellyfin is.

Jellyfin gets read-only access to your media, so it can play everything and
delete nothing. The file says which line to change if you want otherwise.

Radarr, Sonarr and the others are not included. Each one needs a download
client, indexers and folders of its own before it does anything, so installing
them here would only give you four more things that do not work yet. Nextup is
useful without them, and you can connect them whenever you are ready.

### Discover

`/discover` is what to play next, ranked, for each medium this server can rank.
Every row says why it is there.

- **Films** and **Series** need only a Jellyfin library of that kind. One shelf
  each, of what the library already holds and nobody has started, ranked from
  your own playback, favourites and ratings. No Radarr or Sonarr required —
  these are recommendations about what is already there.
- **Books** need a books library. Listenarr enables catalogue search and
  requests, and can resolve missing Audible identifiers for richer suggestions.
  Two shelves: what to
  read next from what the library holds, and what to add that it does not. The
  first is also kept in Jellyfin as a reading list, so you can pick one up from
  any Jellyfin app rather than only from this one — refreshed on a schedule,
  not when somebody happens to visit.

Music is the one medium with no recommendations; there it is search and request
only.

### Import a list

`/import` takes a CSV file, or a pasted list, of films, series, music or books
and turns it into requests as it goes.

Each row is looked up in the same catalogue the search box uses, and an exact
match is asked for there and then, one ordinary request each, against the same
daily limit as search. Close matches are not asked for on a guess: they are
listed for the person to tick or leave, and can be ticked while the rest of the
list is still being looked up. Anything already here, and anything with no
match, is listed separately. The page shows a long list's progress as it goes,
the import page links back to recent lists, and a list a restart interrupted
carries on from where it stopped. Lists take turns a row at a time, so one long
list does not hold up somebody else's short one. Music rows are looked up on
Deezer first and in buskarr's other catalogues only when Deezer has nothing
certain.

Use **Request selected tracks** to confirm close matches or **Ignore selected
tracks** to leave only the selected rows out. Search links keep the source row
attached while you change the query and choose another result. The replacement
uses the import allowance, updates that row and returns to its list; an item
that exceeds today's allowance waits in the same queue as the other imports.

A list of songs is checked against the Jellyfin music library first, so a song
already here is not asked for again or counted against anybody's allowance.
The match keeps versions apart: "Song (Live)" in the library is not "Song" in
the file. A list of songs can also be given a playlist name. The songs the
library holds go into a Jellyfin playlist of that name, the importer's own, in
the order of the file; the rest are asked for and each goes in at its place
when it turns up. A later list of the same name goes into the same playlist,
and nothing in it is added twice. Jellyfin does not tell this service who owns
a playlist, so it adds only to playlists it made: a name that matches somebody
else's playlist is refused rather than added to.

Music is the exception, because music lists are the long ones. A list of
music takes up to 5,000 rows (500 for anything else) and has its own daily
allowance of 200 songs, so it does not use up the requests somebody has for
searching. An album or an artist counts as the songs buskarr actually adds
for it, so songs already in the library or already asked for are free, and
never as more than a day's 200. Until buskarr has counted, an album is held at
the number of tracks the catalogue lists and an artist at 100; the difference
comes back on the queue's next pass. Whatever does not fit waits in a queue
and is asked for by itself on later days, oldest first,
and the import page shows the queue and can stop it. Imported songs reach
buskarr marked as bulk, and buskarr takes turns between people, so one long
list never holds up anybody else's requests.

The first row should be column headings, in any order, separated by commas,
semicolons or tabs, in UTF-8, UTF-16 or Windows-1252. Exports from Spotify
(`Track Name`, `Artist Name(s)`) and Letterboxd (`Name`, `Year`) work as they
are, and so do headings a person would type, such as `Title`, `Film`, `Book`,
`Show`, `Artist`, `Album` or `Author`. One recognised heading is enough to
read the first row as headings, unless something else on that row looks like
data, such as a year. The review page says which line it took for headings.
A list with no headings is read as one title per line, and for music
`Artist - Title` is split into the two. A file with headings but no title
column is refused with the headings that would work.

Music exports with a `Type` column can contain tracks, albums and artists in
one file. Only rows of the chosen kind are imported; rows of the other two
kinds are listed as skipped. TuneMyMusic's `Favorite` and `Playlist` rows are
songs. A type word Nextup does not know is read as the chosen kind, and the
report names it. A track import requires a track/title column and never
substitutes the album column. The original upload is available to its owner
from **Download the original file**, including skipped rows and duplicates,
until the import report expires. Older imports that did not save it cannot
recover those discarded fields. Row references use spreadsheet record numbers;
physical line ranges are also shown for multiline records.

Music comparisons accept encoded spaces, underscores, punctuation, joined
title words, `and`/`N`/`N'`, first/last-name inversion and release labels such
as `- Single`. They retain recording qualifiers such as Live, Remix, Acoustic,
Demo and Single Edit, both when matching and when removing duplicate rows.
Catalogue results need a plausible title and artist before they are offered
as close matches. A different recording already in the library does not
resolve the original row.

To review saved music matches from older versions, stop NextUp and back up its
database, then run `python -m app.import_review --database /data/nextup.db` in
the image. It reports a plan without changing anything. Add `--apply` to move
questionable automatic queue entries back to review and flag earlier requests
that selected another recording. Explicit selections and accepted requests
are preserved; this does not acquire music or delete library files. Lost
record types and duplicate rows require the original CSV to recover.

A shelf is never built while you wait. The first film shelf on a large library
is around twelve seconds of Jellyfin, so the page says it is working on it and
has the shelf on the next load. After that it is instant for an hour, and
`Work out new recommendations` starts a fresh one.

### Versions

That compose file pins `ghcr.io/matalvernaz/nextup:0.2`, so `docker compose
pull` brings you fixes within the 0.2 series and nothing that would change how
your deployment behaves. Move the line to `:0.3` when you want the next one.
`:latest` is whatever master last built, which is the right thing to run only
if you are following development.

Images are published for `linux/amd64` and `linux/arm64`, because a homelab is
as likely to be a small ARM box as an x86 server.

### Configuring it from a file instead

Every setting on those pages is also an environment variable, and **the
environment wins**: a value in a compose file is a statement about a
deployment, so the page shows it, says it is held there, and does not offer to
change it. `.env.example` lists them all with the reasoning attached. Nothing
in it is required — it is for people who would rather describe a deployment
than click through one.

### When something is not working

```sh
docker compose exec nextup python -m app.doctor
```

Nearly every way this can be misconfigured has no symptom otherwise. A quality
profile left unset disables a whole medium on a container that starts and
reports healthy. A Radarr on the wrong port produces a working search box that
finds nothing. `app.doctor` says all of it in one screen, names the variable or
the address in each case, and exits non-zero.

```
Backends
  radarr: configured but not answering. http://localhost:7878/api/v3/system/status
  could not be reached (ConnectError). Inside Docker, 'localhost' is this
  container rather than the host.
  sonarr: not configured: SONARR_QUALITY_PROFILE_ID unset. Series will not be offered.
  listenarr: answered.

Media offered
  Books: 2 library(ies), units book, series, 3 per account per day.
```

### Stock Jellyfin, and the audiobook fork

Films, television and music work on a stock Jellyfin server.

**Books need the audiobook fork of Jellyfin**, which files a whole audiobook as
a single `AudioBook` item. Stock Jellyfin has no such type: its Books libraries
hold ebooks, and audiobooks on a stock server are music albums.

Nextup checks and tells you, on the Backends page and in `app.doctor`, but it
does not refuse the medium on the strength of that check. It cannot: the same
question that distinguishes a stock server from the fork also cannot
distinguish the fork from a fork whose books library is simply empty, which is
every fresh installation. Refusing there would make the first request
impossible. So the check reports, and connecting Listenarr to a stock Jellyfin
gives you a search box that can ask for a book the library will never show
arriving.

## What it does

- **Recommends** what to play next from what the server already holds — films,
  television and audiobooks — from your own playback, favourites and ratings.
  No second catalogue account and no API key of its own.
- **Searches** the catalogues the tools already proxy: TMDB through Radarr,
  TVDB through Sonarr, Audible through Listenarr, Deezer and MusicBrainz
  through buskarr.
- **Requests** one thing, with a per-medium daily allowance for accounts that
  are not Jellyfin administrators. Asking twice for something still on its way
  is free and spends nothing. Asking again for something that arrived and has
  since left the library is a new request, because otherwise a film deleted
  from Jellyfin could never be asked for again by whoever had it.
- **Holds** what somebody asks for past their allowance for a keyholder to
  approve, where `APPROVALS=on`, instead of refusing it. Up to the limit an ask
  goes straight through; past it, it waits, and an approval asks for it at no
  cost to the asker's allowance. A limit of 0 means everything that account
  asks for of that kind waits.
- **Reports** what became of each request: `on_its_way`, `still_looking` or
  `in_library`, with aired, queued and in-library episode counts for
  television, and while it waits a sentence in `detail` saying where its
  download is: downloading, stuck, being added, refused, failed, or nothing
  usable found yet. A client that asks for them also gets
  `waiting_for_approval` and `declined`.
- **Searches again** for a waiting film or series nothing usable has been
  found for: a day after it was asked for, two days after that, four, then
  every week, a few an hour (`RESEARCH_PASS_SECONDS`, `RESEARCH_PER_PASS`;
  a pass length of 0 turns it off). Radarr and Sonarr search once and then
  only watch for new releases, so a copy they missed the first time stayed
  missed. Its `detail` says when the next search is. Not for the rows of an
  imported list.
- **Finishes an import** Radarr or Sonarr refused only because a release was
  named slightly differently from the title, "The Wonders of the World" for
  "Wonders of the World". They find a release by id, then refuse to import
  one whose name does not match and wait for a person. Where that is the
  tool's only complaint, the name differs by no more than a leading article,
  case and punctuation, and a year on it is the title's, the tool is asked
  to go through the download again as the title it was grabbed for. That is
  its own automatic import, so it still turns away a sample, a file that is
  no upgrade or an episode nobody grabbed; anything it will not take is left
  as it was. Each queue is looked at every five minutes
  (`BLOCKED_IMPORT_PASS_SECONDS`; 0 turns it off).
- **Cancels** a request, calling the acquisition off — unless somebody else in
  the household is still waiting for the same thing.

## Four media, one interface

| Medium | Units | Backend | Recommends from |
|---|---|---|---|
| Films | movie | Radarr | your playback, favourites and ratings |
| TV shows | series | Sonarr | the same |
| Music | artist, album, track | buskarr | — |
| Books | book, series | Listenarr | an Audible similarity graph and a local text model |
| Podcasts | none: a show is added in EchoFin, through the Jellyfin fork | — | your listening, and Apple's catalogue for what to add |

One search box with a picker offering Films, TV shows, Songs, Albums, Artists,
Books and Book series, limited to what this deployment supports.
Choose any of them before the first search. Asking for a whole book series is
the same control as asking for a music artist, with a different scope.

## Backends are detected, not declared

A medium is offered when three things are true, each checked separately so a
half-configured install can say which half:

1. Its backend has the settings it needs.
2. The backend answers. Configuration is a shape; reachability is a fact, and
   conflating them is what makes a wrong port look like an empty catalogue.
3. Jellyfin has a library of that kind.

`GET /api/v1/capabilities` publishes the result, so a client draws controls for
what is actually there and nothing at all for what is not. A backend that is
configured and briefly silent keeps its medium and says so, rather than
vanishing and taking somebody's list of outstanding requests with it.

Those three are what it takes to *ask* for something. A film or television
shelf on `/discover` needs only the third: it ranks what the library already
holds, so it is there whether or not an acquisition tool is.

## Signing in

The pages authenticate against Jellyfin (`/Users/AuthenticateByName`) and keep
the access token in a cookie this app signs. Your password is not stored, not
logged, and goes nowhere but Jellyfin.

The JSON API authenticates differently and never sees a password: it
introspects **the caller's own Jellyfin access token** against `GET /Users/Me`,
with no fallback. A service API key is rejected — it carries no user context,
so there would be nobody to charge the request to.

Where a forward-auth proxy is in front of the pages, its header wins. That path
is deliberately unreachable from the API, which is not behind the proxy;
`tests/test_api_auth.py` asserts a request carrying only the proxy header is
refused, under every prefix.

## Arrival is decided on provider ids

A film has arrived when Jellyfin holds an item whose TMDB id matches the one
Radarr was asked for. A whole-series request has arrived when Jellyfin holds
every episode Sonarr currently counts as aired — future episodes stay
monitored, and the request is not closed after its first episode.

Specials are on neither side of that comparison. Sonarr's aired total does not
include them, so the episodes counted here must not either: a series with a
special in the library would otherwise reach the total with real episodes still
missing, one free episode per special.

Books and music are the two exceptions, for the same underlying reason: their
identity does not survive the trip. An audiobook arrives tagged with whichever
ASIN the *other* marketplace issued for the same edition, so arrival is decided
on the title with an author to agree with it. Music reads its state from
buskarr, which placed the file and holds the exact `(artist, title, duration)`
it placed it under.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/info` | That this service is here. The only route needing no token |
| `GET` | `/api/v1/capabilities` | What this server serves, and this account's allowances |
| `GET` | `/api/v1/search?medium=&q=&unit=` | Catalogue hits, marked with what the library holds |
| `GET` | `/api/v1/requests?medium=` | This account's requests and their states |
| `GET` | `/api/v1/recommendations?medium=&libraryId=` | Unstarted items from this account's library, ranked |
| `POST` | `/api/v1/want` | Ask for one thing |
| `PUT` | `/api/v1/seasons` | Which seasons of a series this account usually asks for |
| `POST` | `/api/v1/cancel` | Take one back, or withdraw one waiting for approval |
| `GET` | `/api/v1/approvals` | Keyholders: everything waiting for approval, with who asked |
| `POST` | `/api/v1/approvals/approve` | Keyholders: say yes to one, for everybody who asked |
| `POST` | `/api/v1/approvals/decline` | Keyholders: say no to one, with an optional reason |
| `POST` | `/api/v1/deleted` | Something was deleted from the library; clear what was still acquiring it |
| `POST` | `/api/v1/import` | Hand over a whole list as text; exact matches are asked for as it is looked up |
| `GET` | `/api/v1/import/{id}` | How far that list has got, and what became of each row |
| `POST` | `/api/v1/import/{id}/confirm` | Ask for the near misses somebody chose, and finish the list |
| `POST` | `/api/v1/import/{id}/ignore` | Leave out only the selected undecided lines |
| `POST` | `/api/v1/import/{id}/replace` | Choose a replacement hit for one source line, using the import allowance |
| `GET` | `/api/v1/import/queue` | Music from imported lists still waiting for a later day |
| `DELETE` | `/api/v1/import/queue` | Stop asking for it |

Asks past the allowance wait for a keyholder only where the server says so
(`APPROVALS=on`) and only for a caller that can show a waiting request: the
pages always, and a client that sends `"overLimit": "request"` with `want`
(and with the book routes' `want` and `series/want`). Anything else is refused
at the limit as it always was, and an imported list never waits. The
`approvals` block of `capabilities` says whether asks are held, who approves
them, and, for a keyholder, how many are waiting. `requests?held=true` adds a
person's own waiting and declined asks to their list. Approving asks for the
thing on the asker's behalf, through the same path as any request, and
`seasons` on `approvals/approve` replaces the seasons a series was asked with.
Somebody else asking for the same thing within their allowance settles a
waiting ask for it, and something already on its way for the household is
never held. `APPROVAL_NOTIFY_URL` (ntfy's publish form, with
`APPROVAL_NOTIFY_TOKEN` as a bearer token) is told when something starts
waiting, linking to `PAGES_URL/approvals`.

`deleted` is a report rather than an instruction. A client knows a file has
gone; what that means — a Radarr row to remove so the next sweep does not
download it again, a Listenarr row to drop, a ledger entry to sweep, or nothing
at all — is worked out here. It resolves **against the acquisition tool by
provider id**, not against this service's ledger, because most of what Radarr
and Sonarr hold was never asked for through Nextup and a ledger-first lookup
would clear nothing for it.

`seasons` is how much of a series an ask gets: every season, the latest one to
have aired, a stretch such as seasons 2 to 4, or only new episodes as they air.
The series block of `capabilities` lists the choices, this account's own and
the server's `SERIES_SEASONS_DEFAULT`; both null is a client's cue to ask the
person before their first series. `want` takes a `seasons` object for one ask
and `remember` to keep it as the usual one. The latest season is decided once
Sonarr has the episode list, because the catalogue lists announced seasons as
readily as aired ones. A request is met when the seasons asked for have
arrived, since Sonarr counts only monitored episodes in the total it reports.

`import` takes the file as text rather than rows a client has already parsed.
Comma quoting, byte-order marks and delimiter sniffing are done once, here, in
the same code the web page uses — two parsers disagreeing about one file is a
bug nobody can reproduce. The first call starts the list, and exact matches
are asked for while it is looked up; a row already dealt with comes back as
`held`, with what became of it as its `detail`, so a client that confirms once
offers only the near misses. The second call asks for the near misses a person
ticked and finishes the list. `capabilities` reports `importList`, with
`automatic: true`.

Nothing is taken on the caller's word: Jellyfin is re-read for the provider id
(`409` while it is still there, `503` while it cannot be asked), a tool row
with no file yet is left alone, and an account still waiting on the same thing
stops the clear outright. Files are never deleted on either side.

Served on three prefixes, because a native client derives its address rather
than being told it: `/api/v1` for an address typed in directly, `/nextup/api/v1`
for one derived from a Jellyfin origin, and `/nextread/api/v1` for the
audiobook protocol that shipped before these two services became one.

On that audiobook protocol a book's `summary` also carries `sampleUrl`:
Audible's free five-minute preview, played straight from Audible, or null
where it has none, which is every volume not out yet. `capabilities` reports
`sample`. The web pages link each book to `/sample`, which redirects to the
same file so the browser's own player plays it.

Search hits, book suggestions and requests carry the catalogue's picture as
`imageUrl` and `thumbnailUrl` where it has one: a poster from TMDb or TheTVDB,
a cover from Audible, Deezer or Apple. They are the catalogue's own addresses,
https only, and the thumbnail is the same picture at a row's size (a TMDb
`original` poster is a megabyte; its `w154` is twelve kilobytes). Both are
absent where there is no picture. Film and series hits also carry `genres` and
`certification`, films `studio`, so a client can summarise one without asking
again, and a request keeps its tool's own poster and `overview`. A book's
`summary` carries its cover the same way, and the web pages give each book a
`/summary` page of its own.

`capabilities` takes a `protocol`. Without one the answer is films, series and
music — exactly what shipped. `?protocol=2` adds books. An unknown protocol is
a 400 rather than the nearest shape, so a client newer than its server and a
client with a typo do not both look like a server with fewer media.

## Discovery, and the one thing with no symptom

A native client with nothing typed in its settings looks for this service at
the Jellyfin origin, under `/nextup`. That needs a proxy rule, and leaving it
out is the single easiest half of a deployment to forget: everything answers
correctly on Nextup's own address, the app probes the Jellyfin origin, gets
Jellyfin's own 404, concludes no such service is installed, and draws nothing
at all. There is no error anywhere.

```sh
curl -s https://your-jellyfin-host/nextup/api/v1/info
```

`{"service":"nextup","protocol":1,"protocols":[1,2]}` is right. A 404 means no
client will ever find it. Set `PUBLIC_URL` and Nextup runs that check itself, a
minute after start and hourly after, logging an error that names the address.
Comma-separate it to watch more than one prefix.
Never a health-check failure: your proxy would drop a container that is still
serving its own hostname perfectly well.

## Tests

```sh
./run-tests.sh
```

Each file is a standalone script needing only `fastapi` and `httpx`, so the
suite runs wherever the service runs. `tests/harness.py` **sets** `DB_PATH`
rather than defaulting it, and refuses to delete any file not named
`nextup-test-*`. That guard is not hypothetical: the audiobook service now
merged into this one had a suite that deferred to the surrounding
environment's database path, and inside the live container that was the live
database.

## Licence

MIT.
