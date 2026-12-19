#!/usr/bin/env python3
"""Fetch a tweet from cdn.syndication.twimg.com/tweet-result and print JSON output

Usage: ./syndication.py [-t] [-p] [-c] <tweet_id | tweet_url>

  -t, --token-only   just print the computed token, don't fetch
  -p, --params       print the full query params (token + extras), don't fetch
  -c, --compact      print compact JSON instead of pretty-printed

The embed (platform.twitter.com/embed/embed.Tweet.*.js) builds the request as:
  token  = base36(id / 1e15 * PI) with zeros and '.' removed
  extras = 4-10 params with random-looking names/values, generated from the
           tweet id by a seeded PRNG (xmur3-style hash -> mulberry32).
Both are pure functions of the id, so no prior request is needed. The extras
mean the param names differ per tweet; replaying another tweet's names fails.
"""
import argparse
import json
import math
import re
import sys
from decimal import Decimal

import requests

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

CHARS = "0123456789abcdefghijklmnopqrstuvwxyz"
MASK = 0xFFFFFFFF

URL = "https://cdn.syndication.twimg.com/tweet-result"

FEATURES = ";".join([
    "tfw_timeline_list:",
    "tfw_follower_count_sunset:true",
    "tfw_tweet_edit_backend:on",
    "tfw_refsrc_session:on",
    "tfw_fosnr_soft_interventions_enabled:on",
    "tfw_mixed_media_15897:treatment",
    "tfw_experiments_cookie_expiration:1209600",
    "tfw_show_birdwatch_pivots_enabled:on",
    "tfw_duplicate_scribes_to_settings:on",
    "tfw_use_profile_image_shape_enabled:on",
    "tfw_video_hls_dynamic_manifests_15082:true_bitrate",
    "tfw_legacy_timeline_sunset:true",
    "tfw_tweet_edit_frontend:on",
])

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:164.0) Gecko/20100101 Firefox/164.0",
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://platform.twitter.com",
    "Referer": "https://platform.twitter.com/",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "cross-site",
    "DNT": "1",
    "Sec-GPC": "1",
}


def js_to_string_radix(value: float, radix: int = 36) -> str:
    integer = math.floor(value)
    fraction = value - integer
    delta = 0.5 * (math.nextafter(value, math.inf) - value)
    delta = max(math.nextafter(0.0, 1.0), delta)

    frac_digits = []
    if fraction >= delta:
        while True:
            fraction *= radix
            delta *= radix
            digit = int(fraction)
            frac_digits.append(digit)
            fraction -= digit
            if fraction > 0.5 or (fraction == 0.5 and (digit & 1)):
                if fraction + delta > 1:
                    # round up, propagating the carry
                    while True:
                        if not frac_digits:
                            integer += 1
                            break
                        d = frac_digits.pop()
                        if d + 1 < radix:
                            frac_digits.append(d + 1)
                            break
                    break
            if fraction < delta:
                break

    int_str = ""
    n = int(integer)
    while n:
        n, r = divmod(n, radix)
        int_str = CHARS[r] + int_str
    int_str = int_str or "0"

    out = int_str
    if frac_digits:
        out += "." + "".join(CHARS[d] for d in frac_digits)
    return out


def js_number_to_string(x: float) -> str:
    if x == 0:
        return "0"
    d = Decimal(repr(x)).normalize()
    digits = "".join(map(str, d.as_tuple().digits))
    k = len(digits)
    n = k + d.as_tuple().exponent
    if k <= n <= 21:
        return digits + "0" * (n - k)
    if 0 < n <= 21:
        return digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return "0." + "0" * (-n) + digits
    e = n - 1
    sign = "+" if e >= 0 else "-"
    mant = digits[0] + ("." + digits[1:] if k > 1 else "")
    return f"{mant}e{sign}{abs(e)}"


def js_number(s: str) -> float:
    if s == "":
        return 0.0
    try:
        return float(int(s)) if re.fullmatch(r"\d+", s) else float("nan")
    except ValueError:
        return float("nan")


def imul(a: int, b: int) -> int:
    r = (a * b) & MASK
    return r - (1 << 32) if r & 0x80000000 else r


def to_int32(x: int) -> int:
    x &= MASK
    return x - (1 << 32) if x & 0x80000000 else x


def syndication_token(tweet_id) -> str:
    x = float(str(tweet_id)) / 1e15 * math.pi
    return re.sub(r"0+|\.", "", js_to_string_radix(x, 36))


def _xmur3_ish(s: str) -> int:
    h = 9
    for ch in s:
        h = imul(to_int32(h ^ ord(ch)), 9 ** 9)
    return to_int32(h ^ ((h & MASK) >> 9))


def _mulberry32(seed: int):
    state = seed & MASK

    def rnd() -> float:
        nonlocal state
        state = (state + 1831565813) & MASK
        h = state
        h = imul(h ^ (h >> 15), to_int32(h | 1))
        h = to_int32(h ^ (h + imul(h ^ ((h & MASK) >> 7), to_int32(h | 61))))
        return (((h ^ ((h & MASK) >> 14)) & MASK)) / 4294967296

    return rnd


def extra_params(tweet_id) -> dict:
    sid = str(tweet_id)
    rnd = _mulberry32(_xmur3_ish(sid))
    num = float(sid)

    def m() -> int:
        return math.floor(rnd() * 256)

    def j(e: int, lo: int, hi: int) -> float:
        return float(f"{e * (hi - lo) / 255 + lo:.2f}")

    def name() -> str:
        return js_to_string_radix(rnd(), 36)[2:8]

    def value() -> str:
        s = js_number_to_string(num * m())
        s = s[-int(j(m(), 7, 15)):]
        s = s.split("e")[0] or "-1"
        x = js_number(s[::-1].replace("0", "")) * math.pi
        out = "NaN" if x != x else js_to_string_radix(x, 36)
        return out.replace(".", "8", 1)

    out = {}
    b = 0
    while b < j(m(), 4, 10):
        key = name()
        out[key] = value()
        b += 1
    return out


def build_params(tweet_id) -> dict:
    sid = str(tweet_id)
    params = {
        "features": FEATURES,
        "id": sid,
        "lang": "en",
        "token": syndication_token(sid),
    }
    params.update(extra_params(sid))
    return params


def extract_tweet_id(arg: str) -> int:
    arg = arg.strip()
    if arg.isdigit():
        return int(arg)
    m = re.search(r"/status(?:es)?/(\d+)", arg) or re.search(r"[?&]id=(\d+)", arg)
    if not m:
        sys.exit(f"error: could not find a tweet id in {arg!r}")
    return int(m.group(1))


def fetch_tweet(tweet_id: int) -> requests.Response:
    params = build_params(tweet_id)
    if cffi_requests is not None:
        return cffi_requests.get(URL, params=params, headers=HEADERS,
                                 impersonate="firefox", timeout=20)
    return requests.get(URL, params=params, headers=HEADERS, timeout=20)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("tweet", help="tweet id or tweet url")
    ap.add_argument("-t", "--token-only", action="store_true")
    ap.add_argument("-p", "--params", action="store_true",
                    help="print the query params (without features) and exit")
    ap.add_argument("-c", "--compact", action="store_true")
    args = ap.parse_args()

    tweet_id = extract_tweet_id(args.tweet)

    if args.token_only:
        print(syndication_token(tweet_id))
        return

    if args.params:
        for k, v in build_params(tweet_id).items():
            if k != "features":
                print(f"{k}={v}")
        return

    try:
        r = fetch_tweet(tweet_id)
    except requests.RequestException as e:
        sys.exit(f"error: request failed: {e}")
    except Exception as e:
        sys.exit(f"error: request failed: {e}")

    if r.status_code != 200:
        sys.exit(f"error: HTTP {r.status_code}: {r.text[:300]}")
    if not r.text.strip():
        sys.exit("error: empty response (tweet deleted, protected, or token rejected)")

    try:
        data = r.json()
    except ValueError:
        sys.exit(f"error: response was not JSON: {r.text[:300]}")

    if args.compact:
        print(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
