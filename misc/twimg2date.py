#!/usr/bin/env python3
"""Get the timestamp from a twimg (Twitter image) URL and print search options
to find the originating tweet.

The media id is a snowflake that is created slightly before the tweet itself,
so the search window is [ts, ts + 2s].

You should see the tweet within the search timeframe if the account isn't shaddowbanned.

Usage:
    python twimg2date.py https://pbs.twimg.com/media/GmeLAsLbYAAPGpk.jpg
"""
import base64
import re
import sys
from datetime import datetime, timezone
from urllib.parse import quote_plus, unquote, urlparse

TWITTER_EPOCH_MS = 1288834974657  # 2010-11-04 01:42:54.657 UTC
WINDOW_SECONDS = 2


def media_key(url: str) -> str:
    """Return the media id part of a twimg URL (no extension / query string)."""
    path = unquote(urlparse(url.strip()).path)
    name = path.rsplit("/", 1)[-1]
    return name.split(".", 1)[0]


def snowflake_from_key(key: str) -> int:
    """First 8 bytes of the base64-decoded media key is the snowflake id."""
    chunk = key[:12]  # 12 base64 chars -> 9 bytes, enough for 8
    if len(chunk) < 11 or not re.fullmatch(r"[A-Za-z0-9_\-+/]+", chunk):
        raise ValueError(f"'{key}' doesn't look like a twimg media id")
    raw = base64.urlsafe_b64decode(chunk)  # handles both -_ and +/
    return int.from_bytes(raw[:8], "big")


def main() -> int:
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <twimg url>", file=sys.stderr)
        return 1

    try:
        snowflake = snowflake_from_key(media_key(sys.argv[1]))
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    ms = (snowflake >> 22) + TWITTER_EPOCH_MS
    epoch = ms // 1000
    dt_utc = datetime.fromtimestamp(epoch, tz=timezone.utc)
    dt_local = dt_utc.astimezone()

    since, until = epoch, epoch + WINDOW_SECONDS
    query = f"since_time:{since} until_time:{until} filter:twimg"

    print(f"id: {ms}")
    print(f"Image post date (UTC):   {dt_utc:%F %T} {epoch}")
    print(f"Image post date (local): {dt_local:%F %T %Z}")
    print("Find original tweet using these search options:")
    print(query)
    print("Search URL:")
    print(f"https://x.com/search?q={quote_plus(query)}&f=live")
    return 0


if __name__ == "__main__":
    sys.exit(main())
