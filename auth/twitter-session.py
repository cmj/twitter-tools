#!/usr/bin/env python3
# Load a Twitter session using auth_token (+ ct0), either given directly or
# looked up by username from a sessions.jsonl file.
# Look for sessions.jsonl in the current directory, then ~/.sessions.jsonl

import json
import os
import sys
import traceback

from selenium import webdriver
from selenium.webdriver.firefox.service import Service as FirefoxService

DUMMY_URL = 'https://x.com/i/api/'  # load dummy page for faster auth
TARGET_URL = 'https://x.com'


def find_sessions_file():
    local_path = os.path.join(os.getcwd(), "sessions.jsonl")
    if os.path.isfile(local_path):
        return local_path

    home_path = os.path.expanduser("~/.sessions.jsonl")
    if os.path.isfile(home_path):
        return home_path

    return None


def lookup_username(path, username):
    with open(path, "r") as f:
        for line_num, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                print(f"Warning: skipping malformed JSON on line {line_num} of {path}")
                continue

            if entry.get("username") == username:
                auth_token = entry.get("auth_token")
                ct0 = entry.get("ct0")
                if not auth_token or not ct0:
                    print(f"Error: entry for username '{username}' in {path} "
                          f"is missing auth_token or ct0")
                    sys.exit(1)
                return auth_token, ct0

    return None


def main():
    if len(sys.argv) != 2:
        print(f"Usage: {os.path.basename(__file__)} <auth_token|username>")
        sys.exit(1)

    arg = sys.argv[1]
    ct0 = None
    auth_token = None
    sessions_path = find_sessions_file()
    if sessions_path is not None:
        found = lookup_username(sessions_path, arg)
        if found is not None:
            auth_token, ct0 = found

    if auth_token is None:
        auth_token = arg

    try:
        service = FirefoxService("/usr/local/bin/geckodriver", log_output=sys.stdout)
        driver = webdriver.Firefox(service=service)
    except Exception:
        traceback.print_exc()
        raise

    driver.get(DUMMY_URL)
    driver.add_cookie({"name": "auth_token", "value": auth_token, "domain": ".x.com"})
    if ct0:
        driver.add_cookie({"name": "ct0", "value": ct0, "domain": ".x.com"})
    driver.get(TARGET_URL)

    input("Session loaded. Press Enter to quit...")
    driver.quit()


if __name__ == "__main__":
    main()
