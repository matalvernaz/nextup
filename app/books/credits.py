"""Check a doubled author against the exact edition before asking for a book."""
from .. import logs
from . import audible

log = logs.get("books.credits")


def verified_credit(asin: str, metadata: dict) -> dict:
    """Keep the supplied credit unless the product confirms a repeated pen name.

    A search row can give a single name as both first and last name. Listenarr
    then rejects releases that credit the author just once. Repetition alone
    cannot tell a real two-word name from this error.
    """
    names = metadata.get("authors") or []
    if len(names) != 1 or not isinstance(names[0], str):
        return metadata
    words = names[0].casefold().split()
    if len(words) != 2 or words[0] != words[1] or metadata.get("asin") != asin:
        return metadata

    product = audible.product(asin)
    if not product or product.get("asin") != asin:
        log.warning("Could not verify repeated author for %s, keeping the search credit", asin)
        return metadata
    credits = product.get("authors") or []
    if len(credits) != 1 or not isinstance(credits[0], dict):
        return metadata
    name = (credits[0].get("name") or "").strip()
    if name.casefold() != words[0]:
        return metadata
    log.info("Using the edition's confirmed single author name for %s", asin)
    return {**metadata, "authors": [name]}
