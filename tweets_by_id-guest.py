#!/usr/bin/env python3
"""
tweets_by_id-guest.py

Fetch tweets by id via guest and the TweetResultsByRestIds endpoint
(up to 50 ids per request). No SearchTimeline, no auth_token cookies, no accounts.

  - as arguments:                   ./tweets_by_id-guest.py 2057151976945713298 2057467593687011394
  - or a file (-f/--file):          ./tweets_by_id-guest.py -f ids.txt
  - or via standard input (- or piped): cat ids.txt | ./tweets_by_id-guest.py -

Output (written to ./tweets-<timestamp>/ unless --out-dir is given):
  N.json        raw JSON response for each batch   (disable with --no-json)
  tweets.csv    one row per tweet                  (disable with --no-csv)
  missing.txt   ids that were requested but not returned (deleted/suspended/etc)
  info.txt      run summary
--print-json additionally prints each raw JSON response to stdout.

CSV columns:
Id,Date,Text,Replies,ReTweets,Quotes,Likes,Views,Source,Birdwatch,ConversationId,Url

Optional: if `curl_cffi` is installed it is used (impersonating Firefox) since
X is picky about TLS fingerprints; otherwise plain `requests` is used.
"""

import argparse
import csv
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime

try:
    from curl_cffi import requests as _http
    _IMPERSONATE = "firefox"
except ImportError:  # pragma: no cover
    import requests as _http
    _IMPERSONATE = None

# ads bearer token
BEARER_TOKEN = (
    "AAAAAAAAAAAAAAAAAAAAAPnA9gAAAAAAZHpqKYoDdMCaqTUBktzAdK38BGk"
    "%3DLNsI9r2BHSjZ7cl5wD6Sh6NhxwZd2j8lXDSd6GDoQVYBlzx5Ff"
)

GUEST_ACTIVATE_URL = "https://api.twitter.com/1.1/guest/activate.json"
URL = "https://x.com/i/api/graphql/ZrFhyt8DYdkK3IY6_Le22g/TweetResultsByRestIds"

BATCH_SIZE = 50
INTERVAL = 3  # default seconds to sleep between batch requests (--delay / --no-delay)
RATE_LIMIT_REFRESH_THRESHOLD = 1  # rotate guest token at/below this many requests left
MAX_BAD_GUEST_RETRIES = 2  # 403 / "Bad guest token": refresh the guest token this many times, then give up
MAX_CONSECUTIVE_ERRORS = 5
BACKOFF_BASE = 2
BACKOFF_MAX = 60

GUEST_TOKEN_FILE = os.path.join(tempfile.gettempdir(), "tweets_by_id_guest_token")
GUEST_TOKEN_MAX_AGE = 7200  # guest tokens live ~2 hours

HEADERS_BASE = {
    "authorization": f"Bearer {BEARER_TOKEN}",
    "Referer": "https://ads.x.com/",
    "Origin": "https://ads.x.com",
}

FEATURES = {
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "premium_content_api_read_enabled": False,
    "communities_web_enable_tweet_community_results_fetch": True,
    "c9s_tweet_anatomy_moderator_badge_enabled": True,
    "responsive_web_grok_analyze_button_fetch_trends_enabled": False,
    "responsive_web_grok_analyze_post_followups_enabled": True,
    "rweb_cashtags_composer_attachment_enabled": True,
    "responsive_web_jetfuel_frame": True,
    "responsive_web_grok_share_attachment_enabled": True,
    "responsive_web_grok_annotations_enabled": True,
    "articles_preview_enabled": True,
    "responsive_web_edit_tweet_api_enabled": True,
    "rweb_conversational_replies_downvote_enabled": False,
    "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
    "view_counts_everywhere_api_enabled": True,
    "longform_notetweets_consumption_enabled": True,
    "responsive_web_twitter_article_tweet_consumption_enabled": True,
    "content_disclosure_indicator_enabled": True,
    "content_disclosure_ai_generated_indicator_enabled": True,
    "responsive_web_grok_show_grok_translated_post": True,
    "responsive_web_grok_analysis_button_from_backend": True,
    "post_ctas_fetch_enabled": True,
    "freedom_of_speech_not_reach_fetch_enabled": True,
    "standardized_nudges_misinfo": True,
    "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
    "rweb_cashtags_enabled": True,
    "longform_notetweets_rich_text_read_enabled": True,
    "longform_notetweets_inline_media_enabled": False,
    "profile_label_improvements_pcf_label_in_post_enabled": True,
    "responsive_web_profile_redirect_enabled": False,
    "rweb_tipjar_consumption_enabled": False,
    "verified_phone_label_enabled": False,
    "responsive_web_grok_image_annotation_enabled": True,
    "responsive_web_grok_imagine_annotation_enabled": True,
    "responsive_web_grok_community_note_auto_translation_is_enabled": True,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "responsive_web_graphql_timeline_navigation_enabled": True,
}
FIELD_TOGGLES = {
    "withArticleRichContentState": True,
    "withArticlePlainText": False,
    "withArticleSummaryText": True,
    "withArticleVoiceOver": True,
}

CSV_HEADER = [
    "Id", "Date", "Text", "Replies", "ReTweets", "Quotes", "Likes", "Views",
    "Source", "Birdwatch", "ConversationId", "Url",
]

def make_session():
    if _IMPERSONATE:
        return _http.Session(impersonate=_IMPERSONATE)
    return _http.Session()

def get_guest_token(session, force_refresh=False):
    """Reuse the cached guest token if it's fresh, otherwise activate a new one."""
    if not force_refresh:
        try:
            if time.time() - os.path.getmtime(GUEST_TOKEN_FILE) < GUEST_TOKEN_MAX_AGE:
                with open(GUEST_TOKEN_FILE) as f:
                    token = f.read().strip()
                if token:
                    return token
        except OSError:
            pass

    resp = session.post(GUEST_ACTIVATE_URL, headers={"Authorization": f"Bearer {BEARER_TOKEN}"})
    try:
        token = resp.json().get("guest_token")
    except ValueError:
        token = None
    if not token:
        sys.exit(f"[!] Failed to obtain guest token (status {resp.status_code}): {resp.text[:300]}")

    try:
        with open(GUEST_TOKEN_FILE, "w") as f:
            f.write(token)
    except OSError:
        pass
    return token


def print_rate_limits(headers):
    remaining = headers.get("x-rate-limit-remaining")
    limit = headers.get("x-rate-limit-limit")
    reset = headers.get("x-rate-limit-reset")
    if remaining is None:
        print("x-rate-limit: (missing headers)")
        return None
    reset_str = ""
    if reset:
        try:
            reset_str = datetime.fromtimestamp(int(reset)).strftime("%a %T")
        except (ValueError, OSError):
            reset_str = reset
    print(f"\x1b[32m{remaining}/{limit}\x1b[0m reset: \x1b[94m{reset_str}\x1b[0m")
    try:
        return int(remaining)
    except (TypeError, ValueError):
        return None


ID_RE = re.compile(r"(?:status(?:es)?/)?(\d{1,20})")


def parse_ids(text):
    ids = []
    for token in re.split(r"[\s,\[\]\"'`;]+", text):
        if not token:
            continue
        m = ID_RE.search(token)
        if m and (token.isdigit() or "status" in token):
            ids.append(m.group(1))
    return ids


def collect_ids(args):
    raw = []
    for item in args.ids:
        if item == "-":
            raw.extend(parse_ids(sys.stdin.read()))
        else:
            raw.extend(parse_ids(item))
    if args.file:
        with open(args.file, encoding="utf-8") as f:
            raw.extend(parse_ids(f.read()))
    if not args.ids and not args.file and not sys.stdin.isatty():
        raw.extend(parse_ids(sys.stdin.read()))

    seen, ordered = set(), []
    for i in raw:
        if i not in seen:
            seen.add(i)
            ordered.append(i)
    return ordered


def strip_html(s):
    return re.sub(r"<[^>]+>", "", s or "").strip()


def get_media_url(media):
    mtype = media.get("type")
    if mtype == "photo":
        return media.get("media_url_https", "")
    if mtype in ("video", "animated_gif"):
        variants = media.get("video_info", {}).get("variants", []) or []
        mp4s = [v for v in variants if v.get("content_type") == "video/mp4" and v.get("url")]
        if mp4s:
            return max(mp4s, key=lambda v: v.get("bitrate") or 0)["url"]
    return ""


def expand_entities(text, legacy):
    entities = legacy.get("entities", {}) or {}
    media_list = (legacy.get("extended_entities", {}) or {}).get("media") or entities.get("media") or []
    mapping = {}
    for m in media_list:
        tco, full = m.get("url"), get_media_url(m)
        if tco and full:
            mapping[tco] = full
    for u in entities.get("urls", []) or []:
        tco, expanded = u.get("url"), u.get("expanded_url")
        if tco and expanded and tco not in mapping:
            mapping[tco] = expanded
    for tco, replacement in mapping.items():
        text = text.replace(tco, replacement)
    return text, mapping


def clean_whitespace(t):
    if t is None:
        return ""
    t = t.replace("\n", " ")
    t = re.sub(r" {2,}", " ", t)
    return t.strip()


def format_count(n):
    if n is None or n == "":
        return ""
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return ""


def unwrap_tweet_result(result):
    """Handle TweetWithVisibilityResults wrappers; only return real Tweets."""
    if not result:
        return None
    if result.get("tweet"):
        result = result["tweet"]
    if result.get("__typename") != "Tweet":
        return None
    return result


def screen_name_of(user_result):
    if not user_result:
        return ""
    return (
        user_result.get("core", {}).get("screen_name")
        or user_result.get("legacy", {}).get("screen_name")
        or ""
    )


def birdwatch_value(result):
    pivot = result.get("birdwatch_pivot")
    if pivot and pivot.get("destinationUrl"):
        return pivot["destinationUrl"].replace("twitter", "x", 1)
    return ""


def leading_reply_mentions(legacy):
    entities = legacy.get("entities", {}) or {}
    mentions = entities.get("user_mentions", []) or []
    display_start = (legacy.get("display_text_range") or [0])[0]
    leading = [
        m for m in mentions
        if (m.get("indices") or [None])[0] is not None and m["indices"][0] < display_start
    ]
    leading.sort(key=lambda m: m["indices"][0])
    names = [m.get("screen_name") for m in leading if m.get("screen_name")]
    return " ".join(f"@{n}" for n in names) + " " if names else ""


def quote_unavailable_label(legacy, qresult):
    permalink = (legacy.get("quoted_status_permalink", {}) or {}).get("expanded", "")
    reason = qresult.get("reason")
    label = f"quote unavailable ({reason})" if reason else "quote unavailable"
    return f"{label}: {permalink}" if permalink else label


def build_text(result, depth=0):
    legacy = result.get("legacy", {}) or {}

    rt = (legacy.get("retweeted_status_result") or result.get("retweeted_status_result"))
    if rt and depth == 0:
        inner = unwrap_tweet_result(rt.get("result"))
        if inner:
            inner_sn = screen_name_of(inner.get("core", {}).get("user_results", {}).get("result", {}))
            return clean_whitespace(f"RT @{inner_sn}: {build_text(inner, depth + 1)}")

    note_tweet = result.get("note_tweet", {}).get("note_tweet_results", {}).get("result", {})
    note_text = note_tweet.get("text")
    if note_text:
        base = leading_reply_mentions(legacy) + note_text
    else:
        base = legacy.get("full_text", "")
    base = base.replace("&amp;", "&")

    base, mapping = expand_entities(base, legacy)

    if note_text:
        extras = [full for full in mapping.values() if full not in base]
        if extras:
            base = f"{base} {' '.join(extras)}"

    quoted = result.get("quoted_status_result")
    if quoted:
        qresult = quoted.get("result", {}) or {}
        if qresult.get("__typename") == "TweetWithVisibilityResults":
            qresult = qresult.get("tweet", qresult)
        q_screen_name = screen_name_of(qresult.get("core", {}).get("user_results", {}).get("result", {}))
        if q_screen_name:
            q_legacy = qresult.get("legacy", {}) or {}
            q_text = q_legacy.get("full_text", "").replace("&amp;", "&")
            q_text, _ = expand_entities(q_text, q_legacy)
            base += f" [@{q_screen_name}] {q_text}"
        elif qresult.get("__typename") == "TweetUnavailable":
            base += f" [{quote_unavailable_label(legacy, qresult)}]"
        else:
            base += " [deleted tweet]"

    return clean_whitespace(base)


def extract_row(raw_result):
    result = unwrap_tweet_result(raw_result)
    if not result:
        return None

    legacy = result.get("legacy", {}) or {}
    tweet_id = legacy.get("id_str") or result.get("rest_id", "")
    date = (legacy.get("created_at", "") or "").replace("+0000", "UTC", 1)
    screen_name = screen_name_of(result.get("core", {}).get("user_results", {}).get("result", {}))
    url = f"https://x.com/{screen_name}/status/{tweet_id}" if tweet_id else ""

    return [
        tweet_id,
        date,
        build_text(result),
        format_count(legacy.get("reply_count")),
        format_count(legacy.get("retweet_count")),
        format_count(legacy.get("quote_count")),
        format_count(legacy.get("favorite_count")),
        format_count(result.get("views", {}).get("count")),
        strip_html(result.get("source", "")),
        birdwatch_value(result),
        legacy.get("conversation_id_str", ""),
        url,
    ]


def get_results(data):
    try:
        items = data["data"]["tweetResult"]
    except (KeyError, TypeError):
        return []
    if isinstance(items, dict):
        items = [items]
    return [(i or {}).get("result") for i in (items or [])]


def fetch_batch(session, state, batch):
    variables = {
        "tweetIds": batch,
        "includePromotedContent": True,
        "withBirdwatchNotes": True,
        "withVoice": True,
        "withCommunity": True,
    }
    params = {
        "variables": json.dumps(variables, separators=(",", ":")),
        "features": json.dumps(FEATURES, separators=(",", ":")),
        "fieldToggles": json.dumps(FIELD_TOGGLES, separators=(",", ":")),
    }

    errors = 0
    bad_guest_retries = 0
    while True:
        headers = dict(HEADERS_BASE)
        headers["x-guest-token"] = state["guest_token"]

        resp = session.get(URL, headers=headers, params=params)
        data = None
        try:
            data = resp.json()
        except ValueError:
            body = resp.text[:300].replace("\n", " ")
            print(f"!! non-JSON response (status {resp.status_code}) body={body!r}")

        ok = data is not None and not data.get("errors") and resp.status_code == 200
        remaining = print_rate_limits(resp.headers)

        if ok:
            if remaining is not None and remaining <= RATE_LIMIT_REFRESH_THRESHOLD:
                print(f"[*] Guest token has {remaining} request(s) left - rotating to a fresh one")
                state["guest_token"] = get_guest_token(session, force_refresh=True)
                state["rotations"] += 1
            return data, resp.status_code

        if data is not None and data.get("errors"):
            print(f"[!] API error (status {resp.status_code}): {data['errors']}")
        else:
            print(f"[!] Request failed (status {resp.status_code})")

        # 403 / "Bad guest token" (code 239): get a fresh guest token and retry,
        # at most MAX_BAD_GUEST_RETRIES times before giving up.
        bad_guest = resp.status_code == 403 or any(
            isinstance(e, dict) and e.get("code") == 239 for e in (data or {}).get("errors") or []
        )
        if bad_guest:
            if bad_guest_retries >= MAX_BAD_GUEST_RETRIES:
                return data, (f"gave up after {MAX_BAD_GUEST_RETRIES} guest token refreshes "
                              f"(still HTTP {resp.status_code})")
            bad_guest_retries += 1
            print(f"   -> bad/expired guest token, fetching a new one "
                  f"(refresh {bad_guest_retries}/{MAX_BAD_GUEST_RETRIES})")
            state["guest_token"] = get_guest_token(session, force_refresh=True)
            state["rotations"] += 1
            continue

        errors += 1
        if errors >= MAX_CONSECUTIVE_ERRORS:
            return data, f"gave up after {errors} consecutive errors (last status {resp.status_code})"

        backoff = min(BACKOFF_BASE * (2 ** (errors - 1)), BACKOFF_MAX)
        print(f"   -> new guest token, retrying in {backoff}s ({errors}/{MAX_CONSECUTIVE_ERRORS})")
        state["guest_token"] = get_guest_token(session, force_refresh=True)
        state["rotations"] += 1
        time.sleep(backoff)


def run(args):
    ids = collect_ids(args)
    if not ids:
        sys.exit("[!] No tweet ids given. Pass ids as arguments, with -f FILE, or via stdin (- or a pipe).")

    batches = [ids[i:i + args.batch_size] for i in range(0, len(ids), args.batch_size)]
    print(f"[*] {len(ids)} unique id(s) -> {len(batches)} request(s) of up to {args.batch_size}")

    save_anything = not (args.no_csv and args.no_json)
    dest = args.out_dir or f"tweets-{datetime.now().strftime('%Y-%m-%d_%H%M%S')}"
    if save_anything:
        os.makedirs(dest, exist_ok=True)

    session = make_session()
    state = {"guest_token": get_guest_token(session), "rotations": 0}

    rows = {}
    returned_ids = set()
    status = "completed"
    start = time.time()
    pages = 0

    for n, batch in enumerate(batches, 1):
        print(f"batch \x1b[40m {n}/{len(batches)} \x1b[0m | ids: {len(batch)} | "
              f"guest …{state['guest_token'][-4:]} | elapsed: {int(time.time() - start)}s | tweets: {len(rows)}")

        data, st = fetch_batch(session, state, batch)
        if data is None or isinstance(st, str):
            status = f"partial - {st}"
            print(f"[!] Stopping: {status}")
            break
        pages += 1

        if args.print_json:
            print(json.dumps(data, separators=(",", ":")))
        if not args.no_json:
            with open(os.path.join(dest, f"{n}.json"), "w", encoding="utf-8") as f:
                json.dump(data, f)

        for raw in get_results(data):
            row = extract_row(raw)
            if row and row[0]:
                rows[row[0]] = row
                returned_ids.add(row[0])

        if args.delay > 0 and n < len(batches):
            print(f"[*] sleeping {args.delay:g}s before next batch")
            time.sleep(args.delay)

    missing = [i for i in ids if i not in returned_ids]
    csv_path = None

    if not args.no_csv and rows:
        csv_path = os.path.join(dest, "tweets.csv")
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(CSV_HEADER)
            for i in ids:  # input order
                if i in rows:
                    w.writerow(rows[i])
        print(f"CSV written to {csv_path} ({len(rows)} tweets)")
    elif not args.no_csv:
        print("No tweets returned - skipping CSV write.")

    if save_anything:
        if missing:
            with open(os.path.join(dest, "missing.txt"), "w") as f:
                f.write("\n".join(missing) + "\n")
        info = [
            f"status: {status}",
            f"finished: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"elapsed_seconds: {int(time.time() - start)}",
            f"ids_requested: {len(ids)}",
            f"tweets_returned: {len(rows)}",
            f"ids_missing: {len(missing)}",
            f"requests_ok: {pages}",
            f"guest_token_rotations: {state['rotations']}",
            f"csv: {csv_path or '(none written)'}",
            f"json_saved: {not args.no_json}",
        ]
        with open(os.path.join(dest, "info.txt"), "w") as f:
            f.write("\n".join(info) + "\n")

    print(f"Got {len(rows)}/{len(ids)} tweets" +
          (f"; {len(missing)} not returned (deleted/suspended/protected/age-restricted?)" if missing else "") +
          (f" -> {dest}/" if save_anything else ""))


def parse_args():
    p = argparse.ArgumentParser(
        description="Fetch tweets by id via the guest-token TweetResultsByRestIds endpoint (50 ids per request)."
    )
    p.add_argument("ids", nargs="*",
                   help="tweet ids (or status URLs / JSON lists). Use '-' to read ids from stdin.")
    p.add_argument("-f", "--file", help="file containing tweet ids (any whitespace/comma/JSON/URL format)")
    p.add_argument("-o", "--out-dir", dest="out_dir",
                   help="output directory (default: tweets-<timestamp>)")
    p.add_argument("--no-csv", dest="no_csv", action="store_true", help="don't write tweets.csv")
    p.add_argument("--no-json", dest="no_json", action="store_true", help="don't save raw JSON responses")
    p.add_argument("--print-json", dest="print_json", action="store_true",
                   help="print each raw JSON response to stdout")
    p.add_argument("--batch-size", dest="batch_size", type=int, default=BATCH_SIZE,
                   help=f"ids per request (default/max {BATCH_SIZE})")
    p.add_argument("--delay", dest="delay", type=float, default=INTERVAL,
                   help=f"seconds to sleep between batch requests (default {INTERVAL:g})")
    p.add_argument("--no-delay", dest="no_delay", action="store_true",
                   help="disable the delay between batch requests entirely")
    args = p.parse_args()
    if not 1 <= args.batch_size <= BATCH_SIZE:
        p.error(f"--batch-size must be between 1 and {BATCH_SIZE}")
    if args.delay < 0:
        p.error("--delay must be >= 0")
    if args.no_delay:
        args.delay = 0
    return args


if __name__ == "__main__":
    run(parse_args())
