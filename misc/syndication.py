#!/usr/bin/env python3
"""Fetch tweets from cdn.syndication.twimg.com/tweet-result.

Usage: ./syndication.py [options] <tweet_id | tweet_url>
       ./syndication.py -b [options] [file ...]        many ids/urls; stdin if no files

Output on stdout (pick one; the default is the tweet JSON):
  (default)      the tweet JSON. single: pretty (-c = compact); batch: one compact
                 JSON object per line, live tweets only
  -s, --status   status lines instead: "<id>" if live, otherwise "<id> is <why>"
                   2124630343017718022 is Suspended
                   2129033100395184601 is Age-restricted adult content.
                   2121601125237600677 is DELETED
                 Tombstones that carry text are read from the text; an empty
                 tombstone / 404 / empty body is double checked with the guest
                 GraphQL request (--no-verify skips that).
                 The checker only runs in this mode.
  --cols         like -s but columns: <id> <status> <http> <bytes> [detail]
  --pretty       two lines per tweet:
                   user (Name) \u2714: text media-urls | \u21b3 replies  \u2665 likes
                     | https://x.com/i/status/<id>
                 (\u2714 only when user.is_blue_verified; replies = conversation_count,
                 likes = favorite_count; non-live tweets print their status line)
  --csv          CSV rows with header: Id,Date,Text,Replies,Likes,ConversationId,Url

Text (pretty and CSV): t.co links are replaced by their expanded urls, the t.co
placeholders of attached media are dropped, HTML escapes are decoded, newlines are
flattened to spaces, and the media urls are appended at the end (photo: its image
url; video/gif: the highest bitrate mp4). A quote tweet gets the quoted tweet after
it, built the same way, as:
  <text> <media> [quote:@user] <quoted text> <quoted media> <quoted tweet url>
(the quoted tweet's own link is dropped from the quoter's text so it isn't
repeated). Non-live tweets have no CSV row.
ConversationId: conversation_id_str or self_thread.id_str if the JSON has one, the
tweet's own id if it is not a reply, empty for a reply (syndication does not give
the thread root; in_reply_to_status_id_str is the parent, not the root).

Saving (works with any output format, single or batch):
  -o, --out-dir DIR   save each live tweet as DIR/<id>.json
  --csv-file FILE     also append CSV rows to FILE (header written if file is new)

Other: -t token only | -p print query params | --only live,deleted,... (filter what
is printed) | --no-verify | batch: -j total concurrency (100), -P processes (auto),
--verify-jobs (20), --timeout, --retries, -q (no summary on stderr)

How the request is built (from platform.twitter.com/embed/embed.Tweet.*.js):
  token  = base36(id / 1e15 * PI) with zeros and '.' removed
  extras = 4-10 params with random-looking names/values, generated from the tweet
           id by a seeded PRNG (xmur3-style hash -> mulberry32); pure functions of
           the id, so no prior request is needed.
"""
import argparse
import csv
import io
import json
import math
import multiprocessing
import os
import random
import re
import sys
import threading
import time
from collections import Counter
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


# Second-step check (same request as tw-unauthed.sh): bearer-only GraphQL
# TweetResultByRestId, no guest token and no x-client-transaction-id.
GQL_URL = "https://api.x.com/graphql/WvlrBJ2bz8AuwoszWyie8A/TweetResultByRestId"
GQL_HEADERS = {
    "authorization": "Bearer AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA",
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "content-type": "application/json",
}
GQL_FEATURES = '{"creator_subscriptions_tweet_preview_api_enabled":true,"premium_content_api_read_enabled":false,"communities_web_enable_tweet_community_results_fetch":true,"c9s_tweet_anatomy_moderator_badge_enabled":true,"responsive_web_grok_analyze_button_fetch_trends_enabled":false,"responsive_web_grok_analyze_post_followups_enabled":false,"responsive_web_jetfuel_frame":true,"responsive_web_grok_share_attachment_enabled":true,"articles_preview_enabled":true,"responsive_web_edit_tweet_api_enabled":true,"graphql_is_translatable_rweb_tweet_is_translatable_enabled":true,"view_counts_everywhere_api_enabled":true,"longform_notetweets_consumption_enabled":true,"responsive_web_twitter_article_tweet_consumption_enabled":true,"tweet_awards_web_tipping_enabled":false,"responsive_web_grok_show_grok_translated_post":false,"responsive_web_grok_analysis_button_from_backend":true,"creator_subscriptions_quote_tweet_preview_enabled":false,"freedom_of_speech_not_reach_fetch_enabled":true,"standardized_nudges_misinfo":true,"tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled":true,"longform_notetweets_rich_text_read_enabled":true,"longform_notetweets_inline_media_enabled":true,"payments_enabled":false,"profile_label_improvements_pcf_label_in_post_enabled":true,"responsive_web_profile_redirect_enabled":false,"rweb_tipjar_consumption_enabled":true,"verified_phone_label_enabled":false,"responsive_web_grok_image_annotation_enabled":true,"responsive_web_grok_imagine_annotation_enabled":true,"responsive_web_grok_community_note_auto_translation_is_enabled":false,"responsive_web_graphql_skip_user_profile_image_extensions_enabled":false,"responsive_web_graphql_timeline_navigation_enabled":true,"responsive_web_enhance_cards_enabled":false}'
GQL_FIELD_TOGGLES = '{"withArticleRichContentState":true,"withArticlePlainText":false,"withGrokAnalyze":false,"withDisallowedReplyControls":false}'


def js_to_string_radix(value: float, radix: int = 36) -> str:
    """Port of V8's DoubleToRadixCString for non-negative finite values."""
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
    """JS String(number) for finite non-negative doubles (shortest digits)."""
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
    """JS Number(str) for the digit strings seen here ('' -> 0, junk -> NaN)."""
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
    """The 4-10 random-looking params the embed adds to tweet-result."""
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


_HTML = {"&amp;": "&", "&gt;": ">", "&lt;": "<", "&nbsp;": " ", "&quot;": '"',
         "&#39;": "'"}
_HTML_RE = re.compile("|".join(map(re.escape, _HTML)))
CSV_HEADER = ["Id", "Date", "Text", "Replies", "Likes", "ConversationId", "Url"]


def media_urls(t: dict) -> list:
    """Direct media links: photo -> image url, video/gif -> best mp4 variant."""
    out = []
    for m in t.get("mediaDetails") or []:
        url = None
        if m.get("type") in ("video", "animated_gif"):
            mp4 = [v for v in (m.get("video_info") or {}).get("variants") or []
                   if v.get("content_type") == "video/mp4" and v.get("url")]
            if mp4:
                url = max(mp4, key=lambda v: v.get("bitrate") or 0)["url"]
        url = url or m.get("media_url_https")
        if url and url not in out:
            out.append(url)
    if not out:
        for ph in t.get("photos") or []:
            if ph.get("url") and ph["url"] not in out:
                out.append(ph["url"])
    return out


def _body(t: dict, drop_status_ids=()) -> str:
    """Text of one tweet: expanded urls inline, media t.co placeholders dropped,
    HTML escapes decoded, whitespace flattened. Links to the tweets in
    drop_status_ids (the quoted tweet's permalink) are removed."""
    text = str(t.get("text") or "")
    ent = t.get("entities") or {}
    for u in ent.get("urls") or []:
        url, exp = u.get("url"), u.get("expanded_url")
        if not url:
            continue
        if exp and any(re.search(rf"/status/{i}(?!\d)", exp) for i in drop_status_ids):
            text = text.replace(url, "")
        elif exp:
            text = text.replace(url, exp)
    for m in (ent.get("media") or []) + (t.get("mediaDetails") or []):
        if m.get("url"):
            text = text.replace(m["url"], "")
    text = _HTML_RE.sub(lambda m: _HTML[m.group(0)], text)
    return " ".join(text.split())


def tweet_text(t: dict) -> str:
    """One-line text: expanded urls inline, media urls appended at the end, and
    for a quote tweet the quoted tweet after it:
      <text> <media urls> [quote:@user] <quoted text> <quoted media urls> <quoted url>"""
    q = t.get("quoted_tweet")
    q = q if isinstance(q, dict) and q.get("id_str") else None
    parts = [_body(t, [q["id_str"]] if q else ())] + media_urls(t)
    if q:
        who = (q.get("user") or {}).get("screen_name") or "?"
        parts += [f"[quote:@{who}]", _body(q)] + media_urls(q) + [tweet_url(q)]
    return " ".join(p for p in parts if p)


def tweet_url(t: dict) -> str:
    return f"https://x.com/i/status/{t.get('id_str', '')}"


def conversation_id(t: dict) -> str:
    cid = t.get("conversation_id_str") or (t.get("self_thread") or {}).get("id_str")
    if cid:
        return str(cid)
    if not t.get("in_reply_to_status_id_str"):
        return str(t.get("id_str") or "")
    return ""


def pretty_text(t: dict) -> str:
    u = t.get("user") or {}
    who = str(u.get("screen_name") or "?")
    if u.get("name"):
        who += f" ({u['name']})"
    if u.get("is_blue_verified"):
        who += " \u2714"
    return (f"{who}: {tweet_text(t)} | \u21b3 {t.get('conversation_count') or 0}  "
            f"\u2665 {t.get('favorite_count') or 0} | {tweet_url(t)}")


def csv_row(t: dict) -> list:
    return [t.get("id_str", ""), t.get("created_at", ""), tweet_text(t),
            t.get("conversation_count") or 0, t.get("favorite_count") or 0,
            conversation_id(t), tweet_url(t)]


def csv_line(row: list) -> str:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerow(row)
    return buf.getvalue()


def _make_session():
    if cffi_requests is not None:
        s = cffi_requests.Session(impersonate="firefox")
    else:
        s = requests.Session()
        ad = requests.adapters.HTTPAdapter(pool_connections=1, pool_maxsize=1,
                                           max_retries=0)
        s.mount("https://", ad)
        s.mount("http://", ad)
    s.headers.update(HEADERS)
    return s


def _make_gql_session():
    if cffi_requests is not None:
        s = cffi_requests.Session(impersonate="chrome")
    else:
        s = requests.Session()
        ad = requests.adapters.HTTPAdapter(pool_connections=1, pool_maxsize=1,
                                           max_retries=0)
        s.mount("https://", ad)
        s.mount("http://", ad)
    s.headers.update(GQL_HEADERS)
    return s


def _interpret_gql(result):
    """Mirror tw-unauthed.sh's jq:
         .reason // .tombstone.text.text // .legacy.full_text // "DELETED"
       -> (status, detail)"""
    if not isinstance(result, dict):
        return ("deleted", "DELETED")
    reason = result.get("reason")
    if reason:
        reason = str(reason)
        return (re.sub(r"\s+", "-", reason.strip()).lower(), reason)
    ts = (result.get("tombstone") or {}).get("text")
    if ts:
        text = re.sub(r"[\n ]+", " ", str(ts.get("text", "")))
        text = re.sub(r" This.*", "", text).strip()
        low = text.lower()
        return ("age-restricted" if low.startswith("age-restricted") else "tombstone",
                text or "tombstone")
    tweet = result if result.get("legacy") else (result.get("tweet") or {})
    if isinstance(tweet, dict) and tweet.get("legacy"):
        return ("live", "via-graphql")
    return ("deleted", "DELETED")


def _verify(sess, tid, timeout, retries, gql_url):
    """Second check for an empty tombstone / 404. -> (status, detail) or None."""
    params = {
        "variables": '{"tweetId":"%s","withCommunity":false,'
                     '"includePromotedContent":false,"withVoice":false}' % tid,
        "features": GQL_FEATURES,
        "fieldToggles": GQL_FIELD_TOGGLES,
    }
    for attempt in range(retries + 1):
        retry = False
        try:
            r = sess.get(gql_url, params=params, timeout=timeout)
        except Exception:
            retry = True
        else:
            if r.status_code == 200:
                try:
                    d = json.loads(r.content)
                except ValueError:
                    return None
                data = d.get("data") if isinstance(d, dict) else None
                if not isinstance(data, dict):
                    return None
                res = (data.get("tweetResult") or {}).get("result")
                return _interpret_gql(res)
            if r.status_code == 429 or r.status_code >= 500:
                retry = True
            else:
                return None
        if retry and attempt < retries:
            time.sleep(0.5 * 2 ** attempt * (0.5 + random.random()))
    return None


def _syndication_tombstone(d):
    """Classify a syndication response by its tombstone text, no extra request.
    -> None (not a tombstone)
       ("", "")          empty tombstone ("tombstone": {}): reason unknown,
                         usually age-restricted -> needs the GraphQL check
       (status, detail)  text says why; detail matches tw-unauthed.sh's wording"""
    if not isinstance(d, dict) or d.get("__typename") != "TweetTombstone":
        return None
    text = ((d.get("tombstone") or {}).get("text") or {}).get("text")
    if not text:
        return ("", "")
    t = re.sub(r"\s+", " ", str(text)).strip()
    low = t.lower()
    if re.search(r"deleted by the (post|tweet) author", low):
        return ("deleted", "DELETED")
    if "suspended account" in low:
        return ("suspended", "Suspended")
    if "limits who can view" in low:
        return ("protected", "Protected")
    return ("tombstone", re.sub(r"\s*Learn more\s*$", "", t))


def _result(tid, status, code=0, n=0, detail="", needs=False, data=None,
            tweet=None, raw=""):
    return {"id": str(tid), "status": status, "code": code, "n": n,
            "detail": detail, "needs": needs, "data": data, "tweet": tweet,
            "raw": raw}


def _fetch(sess, tid, timeout, retries):
    """One syndication request (with retries) -> result dict (see _result)."""
    params = build_params(tid)
    last = _result(tid, "error", raw="request failed")
    for attempt in range(retries + 1):
        try:
            r = sess.get(URL, params=params, timeout=timeout)
        except Exception as e:
            last = _result(tid, "error", raw=str(e)[:300])
        else:
            code, body = r.status_code, r.content
            n = len(body)
            raw = body[:300].decode("utf-8", "replace")
            if code == 200:
                if n == 0:
                    return _result(tid, "deleted", 200, 0, "empty response", True)
                try:
                    d = json.loads(body)
                except ValueError:
                    return _result(tid, "error", 200, n, raw=raw)
                if (isinstance(d, dict) and d.get("id_str")
                        and d.get("__typename") != "TweetTombstone"):
                    return _result(tid, "live", 200, n, data=d, tweet=d)
                info = _syndication_tombstone(d)
                if info and info[0]:
                    return _result(tid, info[0], 200, n, info[1], data=d)
                if info:
                    return _result(tid, "tombstone", 200, n, "empty tombstone",
                                   True, data=d)
                return _result(tid, "deleted", 200, n, "no tweet", True, data=d)
            if code == 404:
                return _result(tid, "deleted", 404, n, "not found", True, raw=raw)
            if code == 403:
                return _result(tid, "forbidden", 403, n, raw=raw)
            last = _result(tid, "error", code, n, raw=raw)
            if not (code == 429 or code >= 500):
                return last
        if attempt < retries:
            time.sleep(0.25 * 2 ** attempt * (0.5 + random.random()))
    return last


class _State:
    """Per-thread sessions (keep-alive connections are reused)."""
    def __init__(self):
        self.sess = _make_session()
        self.gsess = None


def process_id(tid, st, o, vsem):
    r = _fetch(st.sess, tid, o["timeout"], o["retries"])
    if r["needs"] and o["verify"]:

        with vsem:
            if st.gsess is None:
                st.gsess = _make_gql_session()
            v = _verify(st.gsess, tid, o["timeout"], o["retries"], o["gql_url"])
        if v is None:
            r["detail"] = "unverified"
        else:
            r["status"], r["detail"] = v
    return r


_WLOCK = threading.Lock()


def _locked_write(fd, text):
    b = text.encode("utf-8")
    with _WLOCK:
        while b:
            b = b[os.write(fd, b):]


def status_line(r) -> str:
    st, det = r["status"], r["detail"]
    if st == "live" and not det:
        return r["id"]
    if st == "live":
        return f"{r['id']} is live (only visible via guest graphql)"
    return f"{r['id']} is {det or st}"


def render(r, o, single):
    """stdout text for this result (with trailing newline) or None."""
    fmt, tw = o["fmt"], r["tweet"]
    if fmt == "json":
        d = r["data"] if single else tw
        if d is None:
            return None
        if single and not o["compact"]:
            return json.dumps(d, ensure_ascii=False, indent=2) + "\n"
        return json.dumps(d, ensure_ascii=False, separators=(",", ":")) + "\n"
    if fmt == "status":
        return status_line(r) + "\n"
    if fmt == "cols":
        return (f"{r['id']} {r['status']} {r['code']} {r['n']}"
                + (f" {r['detail']}" if r["detail"] else "") + "\n")
    if fmt == "pretty":
        return (pretty_text(tw) if tw else status_line(r)) + "\n"
    if fmt == "csv":
        return csv_line(csv_row(tw)) if tw else None
    return None


def _save_json(out_dir, tid, data):
    path = os.path.join(out_dir, f"{tid}.json")
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def emit_result(r, o, csv_fd, single=False):
    out = render(r, o, single)
    if out and (o["only"] is None or r["status"] in o["only"]):
        _locked_write(1, out)
    tw = r["tweet"]
    if tw:
        if o["out_dir"]:
            _save_json(o["out_dir"], r["id"], tw)
        if csv_fd is not None:
            _locked_write(csv_fd, csv_line(csv_row(tw)))


def _setup_outputs(o):
    """Parent-side, before any worker starts: dirs and CSV headers."""
    if o["out_dir"]:
        os.makedirs(o["out_dir"], exist_ok=True)
    if o["csv_file"]:
        if not os.path.exists(o["csv_file"]) or os.path.getsize(o["csv_file"]) == 0:
            with open(o["csv_file"], "a", encoding="utf-8") as f:
                f.write(csv_line(CSV_HEADER))
    if o["fmt"] == "csv":
        _locked_write(1, csv_line(CSV_HEADER))


def _open_csv(o):
    if not o["csv_file"]:
        return None
    return os.open(o["csv_file"], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)


def parse_tweet_id(arg: str):
    """Return an int tweet id from a bare id or a url, else None."""
    arg = arg.strip()
    if arg.isdigit():
        return int(arg)
    m = re.search(r"/status(?:es)?/(\d+)", arg) or re.search(r"[?&]id=(\d+)", arg)
    return int(m.group(1)) if m else None


def extract_tweet_id(arg: str) -> int:
    tid = parse_tweet_id(arg)
    if tid is None:
        sys.exit(f"error: could not find a tweet id in {arg!r}")
    return tid


def _init_worker(lock):
    global _WLOCK
    _WLOCK = lock


def _run_chunk(job):
    """One worker process: a thread pool pulling ids from a shared iterator."""
    global URL
    ids, nthreads, o, vper = job
    URL = o["url"]
    vsem = threading.BoundedSemaphore(max(1, vper))
    csv_fd = _open_csv(o)
    it = iter(ids)
    lock = threading.Lock()
    stop = threading.Event()
    results = []

    def worker():
        st = _State()
        counts = Counter()
        while not stop.is_set():
            with lock:
                tid = next(it, None)
            if tid is None:
                break
            r = process_id(str(tid), st, o, vsem)
            counts[r["status"]] += 1
            try:
                emit_result(r, o, csv_fd)
            except BrokenPipeError:
                stop.set()
        results.append(counts)

    threads = [threading.Thread(target=worker, daemon=True)
               for _ in range(max(1, min(nthreads, len(ids))))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    total = Counter()
    for c in results:
        total.update(c)
    return total


def run_batch(files, o, jobs, procs, verify_jobs, quiet):
    global _WLOCK
    ids, bad = [], 0
    handles = [open(f) if f != "-" else sys.stdin for f in files] or [sys.stdin]
    for h in handles:
        for line in h:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            tid = parse_tweet_id(line)
            if tid is None:
                bad += 1
            else:
                ids.append(tid)
    if not ids:
        sys.exit("error: no tweet ids on input")

    if procs <= 0:
        procs = 1 if len(ids) <= 3000 else min(os.cpu_count() or 1, 8)
    procs = max(1, min(procs, jobs, len(ids)))
    per = max(1, -(-jobs // procs))
    vper = max(1, -(-verify_jobs // procs))
    chunks = [ids[i::procs] for i in range(procs)]
    work = [(c, per, o, vper) for c in chunks]

    try:
        _setup_outputs(o)
    except BrokenPipeError:
        return
    t0 = time.time()
    if procs == 1:
        totals = [_run_chunk(work[0])]
    else:
        lock = multiprocessing.Lock()
        _WLOCK = lock
        with multiprocessing.Pool(procs, initializer=_init_worker,
                                  initargs=(lock,)) as pool:
            totals = pool.map(_run_chunk, work)
    dt = time.time() - t0

    if not quiet:
        c = Counter()
        for t in totals:
            c.update(t)
        summary = " ".join(f"{k}={v}" for k, v in sorted(c.items()))
        extra = f" skipped_lines={bad}" if bad else ""
        hint = ""
        if o["fmt"] in ("json", "csv") and sum(c.values()) != c.get("live", 0):
            hint = "  (non-live tweets are skipped; -s shows why)"
        print(f"# {len(ids)} ids in {dt:.1f}s ({len(ids) / max(dt, 1e-9):.0f}/s, "
              f"{procs} proc x {per} threads): {summary}{extra}{hint}",
              file=sys.stderr)


def _error_message(r) -> str:
    if r["code"] == 0:
        return f"error: request failed: {r['raw']}"
    if r["code"] == 200 and r["n"] == 0:
        return "error: empty response (tweet deleted, protected, or token rejected)"
    if r["code"] == 200:
        return f"error: response was not JSON: {r['raw']}"
    return f"error: HTTP {r['code']}: {r['raw']}"


def main():
    global URL
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("tweet", nargs="*",
                    help="tweet id or url (batch mode: input files, '-' = stdin)")
    fm = ap.add_mutually_exclusive_group()
    fm.add_argument("-s", "--status", dest="fmt", action="store_const",
                    const="status", help="print status lines instead of the JSON")
    fm.add_argument("--short", dest="fmt", action="store_const", const="status",
                    help=argparse.SUPPRESS)
    fm.add_argument("--cols", dest="fmt", action="store_const", const="cols",
                    help="status as columns: id status http bytes [detail]")
    fm.add_argument("--pretty", dest="fmt", action="store_const", const="pretty",
                    help="one-line summary per tweet")
    fm.add_argument("--csv", dest="fmt", action="store_const", const="csv",
                    help="CSV rows: Id,Date,Text,Replies,Likes,ConversationId,Url")
    ap.add_argument("-o", "--out-dir", metavar="DIR",
                    help="save each live tweet as DIR/<id>.json")
    ap.add_argument("--csv-file", metavar="FILE",
                    help="also append CSV rows to FILE (header added if new)")
    ap.add_argument("-t", "--token-only", action="store_true")
    ap.add_argument("-p", "--params", action="store_true",
                    help="print the query params (without features) and exit")
    ap.add_argument("-c", "--compact", action="store_true",
                    help="single mode: compact JSON")
    ap.add_argument("-b", "--batch", action="store_true",
                    help="read many ids/urls from files or stdin")
    ap.add_argument("-j", "--jobs", type=int, default=100,
                    help="batch: total concurrent requests (default 100)")
    ap.add_argument("-P", "--procs", type=int, default=0,
                    help="batch: worker processes (default auto)")
    ap.add_argument("--timeout", type=float, default=10)
    ap.add_argument("--retries", type=int, default=2)
    ap.add_argument("--only", help="only print these statuses (comma list)")
    ap.add_argument("--no-verify", action="store_true",
                    help="with -s/--cols: skip the guest GraphQL double check")
    ap.add_argument("--verify-jobs", type=int, default=20,
                    help="batch: concurrent GraphQL double checks (default 20)")
    ap.add_argument("-q", "--quiet", action="store_true")
    ap.add_argument("--url", default=URL, help=argparse.SUPPRESS)
    ap.add_argument("--gql-url", default=GQL_URL, help=argparse.SUPPRESS)
    args = ap.parse_args()
    URL = args.url
    fmt = args.fmt or "json"

    o = {"fmt": fmt, "compact": args.compact,
         "verify": fmt in ("status", "cols") and not args.no_verify,
         "out_dir": args.out_dir, "csv_file": args.csv_file,
         "only": set(args.only.split(",")) if args.only else None,
         "timeout": args.timeout, "retries": args.retries,
         "gql_url": args.gql_url, "url": args.url}

    if args.batch:
        try:
            run_batch(args.tweet, o, args.jobs, args.procs, args.verify_jobs,
                      args.quiet)
        except KeyboardInterrupt:
            sys.exit(130)
        return

    if len(args.tweet) != 1:
        ap.error("expected exactly one tweet id or url (or use -b for many)")
    tweet_id = extract_tweet_id(args.tweet[0])

    if args.token_only:
        print(syndication_token(tweet_id))
        return
    if args.params:
        for k, v in build_params(tweet_id).items():
            if k != "features":
                print(f"{k}={v}")
        return

    try:
        _setup_outputs(o)
        r = process_id(str(tweet_id), _State(), o, threading.BoundedSemaphore(1))
        if fmt == "json" and r["data"] is None:
            sys.exit(_error_message(r))
        emit_result(r, o, _open_csv(o), single=True)
    except BrokenPipeError:
        return
    if fmt == "csv" and not r["tweet"]:
        print(f"not a live tweet: {status_line(r)}", file=sys.stderr)
        sys.exit(1)
    if r["status"] == "error":
        sys.exit(1)


if __name__ == "__main__":
    main()
