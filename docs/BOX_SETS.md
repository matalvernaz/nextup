# Checking an audiobook box set offline

From the root of a Nextup checkout, run the fictional examples or the tests with
Python 3.12 or later. Both use only the standard library.

```sh
python3 -B tests/box_set_preview.py
python3 -B tests/test_box_sets.py
```

The first example lists three individual recordings in the order they play in
the set. The other two give reasons why the contents are unknown. One recording
is missing in the second example. The third has no proof of how the request was
made. A partial list could be mistaken for the entire set, so the report only
names titles when every comparison succeeds.

The preview has no connection to the service. It reads no ledger, configuration,
library or catalogue. It cannot tell whether a book is available or whether a
search has finished. It makes no requests and changes no accounts, allowances,
monitoring, metadata or notifications.

## What the examples assume

`tests/box_set_preview.py` constructs the inputs for the pure `diagnose`
function in `app/books/box_sets.py`. The inputs model facts already verified
independently. The checker tests their consistency. It cannot authenticate a
receipt, a manifest or a recording ID. No live source for these inputs is
assumed.

* A single receipt must document a direct request for the same person, medium,
  set ASIN and request generation. A cancellation followed by another request
  requires new evidence. Only outstanding individual book requests qualify.
  The allowance, a missing import record or an old ledger entry cannot
  distinguish a direct request from a list import or series expansion.
* A complete publisher manifest accounts for the whole set as 2 to 20 complete
  books in playback order. Its total is supplied independently of the entries.
  Playback positions start at one within the set. An itemized manifest can
  cover a set whose title has no numbers. A series range or an apparently
  complete page of matches cannot establish the contents. Leave completeness
  unconfirmed if any bonus material, lessons or other parts are unaccounted for.
* If the set or any member carries an explicit series number, supply the
  independently verified `series_number` for every entry. For example, the
  first entry in “Books 4–6” has playback position 1 and series number 4.
  The checker compares consecutive numbers from 1 to 9999 with simple
  English labels at the end of a title, such as “Books 4–6”, “Volumes 4 to 6”
  and “Book 5”. Conflicting numbers, missing evidence for a recognized label
  and complex ranges such as “Books 4–6.5” all give an unknown result. For
  wording the checker cannot recognize, the fixture author must reconcile
  the numbering before marking the manifest complete.
* Each entry specifies the exact recording ID, standalone ASIN, title and
  minutes. Compare the independently identified editions as a group, retaining
  duplicates and competing editions. The checker rejects missing, repeated
  or extra recordings and different storefront aliases. Two distinct
  recordings may share a display title. The fixture uses invented recording
  IDs. They cannot be inferred from title, narrator or length.
* This comparison covers released, unabridged narrated books with the same
  publisher, storefront, language, authors and narrators throughout. Credits
  allow variations in order, case, spacing and periods after single initials.
  Courses, dramatizations and GraphicAudio editions are outside this check.
  Runtimes must agree within both ten minutes and three percent of the shorter
  duration, per recording and for the whole set. Matching lengths alone prove
  nothing about missing material.

## How Nextup records a direct request

The service records a private ID when an authenticated single-book submission
creates a new request. This identifies one submission through the API or a web
form. It cannot establish that a person clicked a button. The offline examples
still use fictional receipts and never read these IDs.

Browser forms need a verified session or trusted proxy identity and evidence
of the page origin. Proxied installations also need `PAGES_URL` set to the
browser address. A fallback account or missing origin evidence can still
submit a request under the existing rules, but no ID is recorded. The token
API needs no browser headers.

Existing rows, imports, series expansions, follows and requests admitted later
from a hold have no such proof. Repeating a request leaves its original
record unchanged. Canceling and submitting again creates a different request.
An ID captured before cancellation cannot identify the new request, even if
the timestamps are identical. These IDs alone never authorize a search.

## Simulated playback

The tests can supply a new pass ID and fictional observations from that pass.
Each recording needs a distinct item for the requester with the exact ASIN,
visibility, playback permission and every expected part in order. A failed
refresh cannot reuse an earlier pass. An administrator view or a cached shelf
cannot establish access. Even a successful simulation leaves live ownership
and playability unknown.

The report cannot authorize a download or settle a request. Automatic searches
would also require a verified unsuccessful search for this set and a handoff
that excludes concurrent work and records who created each book. A queued
search or elapsed time cannot establish that.
