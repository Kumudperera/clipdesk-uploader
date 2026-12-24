#!/usr/bin/env python3
"""Upload videos to TikTok from the terminal, using TikTok's official API.

Two modes:
    draft   (default) sends the video to your TikTok inbox; you add the caption and post it in the app
    direct  posts it straight to your profile (private only, unless TikTok has audited your app)

Usage:
    python upload.py --setup                    connect a TikTok account (saved in token.json)
    python upload.py --setup --direct           the same, and also ask for permission to post directly
    python upload.py                            upload the video(s) in video.json
    python upload.py clip.mp4                   send one video file as a draft
    python upload.py other.json                 upload from another JSON file
    python upload.py --token PATH --account ME  use another account's token, and check it
    python upload.py --dry-run                  check everything, upload nothing
    python upload.py --check                    only check the JSON file (offline)
    python upload.py --whoami                   show which account the token belongs to
    python upload.py --status PUBLISH_ID        show the status of an upload
"""
import argparse
import getpass
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

try:
    import requests
except ImportError:
    sys.exit("The 'requests' library is missing. Run: pip install -r requirements.txt")

HERE = Path(__file__).resolve().parent
APP_PATH = HERE / "app.json"
DEFAULT_TOKEN_PATH = HERE / "token.json"
DEFAULT_VIDEO_JSON = HERE / "video.json"

AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
API = "https://open.tiktokapis.com/v2"
REDIRECT_PORT = 3455
REDIRECT_URI = f"http://127.0.0.1:{REDIRECT_PORT}/callback/"
LOGIN_TIMEOUT = 300

SCOPE_DRAFT = "video.upload"
SCOPE_DIRECT = "video.publish"
BASE_SCOPES = ["user.info.basic", SCOPE_DRAFT]

MIME_TYPES = {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}
PRIVACY = {
    "public": "PUBLIC_TO_EVERYONE",
    "friends": "MUTUAL_FOLLOW_FRIENDS",
    "followers": "FOLLOWER_OF_CREATOR",
    "private": "SELF_ONLY",
}
BOOL_KEYS = ("allow_comments", "allow_duet", "allow_stitch", "ai_generated", "your_brand", "branded_content")
DIRECT_ONLY_KEYS = ("privacy", "cover_ms") + BOOL_KEYS
VIDEO_KEYS = {"file", "caption", "mode"} | set(DIRECT_ONLY_KEYS)

MAX_CAPTION = 2200               # counted in UTF-16 units, like TikTok does
CHUNK = 10_000_000               # the last chunk also takes the remainder
MAX_RETRIES = 5

HINTS = {
    "access_token_invalid": "Sign in again with --setup.",
    "scope_not_authorized": "This account hasn't granted that permission. Run --setup again "
                            "(add --direct if you want to post directly).",
    "unaudited_client_can_only_post_to_private_accounts":
        "TikTok hasn't audited your app, so direct posts need a private account and \"privacy\": \"private\".\n"
        "  Use \"mode\": \"draft\" to post publicly: you finish the post in the TikTok app.",
    "spam_risk_too_many_pending_share":
        "TikTok allows 5 unposted drafts per 24 hours. Post or discard some in the app, or wait.",
    "spam_risk_too_many_posts": "This account reached its daily posting limit. Try again tomorrow.",
    "spam_risk_user_banned_from_posting": "TikTok has blocked this account from posting. Don't retry.",
    "reached_active_user_cap": "Your app reached its daily user limit. Try again tomorrow.",
    "privacy_level_option_mismatch": "That privacy option isn't available for this account.",
}


class TikTokError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- #
# Files
# --------------------------------------------------------------------------- #

def read_json(path):
    # utf-8-sig also reads files saved with a byte-order mark (e.g. by PowerShell).
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path, data):
    """Write through a temporary file, so an interruption can't leave a half-written token."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #

def api_error(resp):
    """Return a TikTokError for a failed API response, or None if it succeeded."""
    try:
        body = resp.json()
    except ValueError:
        body = None
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):            # normal API calls (can be an error even with HTTP 200)
        code, msg = err.get("code"), err.get("message")
        if code == "ok" and resp.ok:
            return None
    elif err:                            # sign-in calls
        code, msg = err, body.get("error_description")
    elif resp.ok and body is not None:
        return None
    else:
        code, msg = None, f"HTTP {resp.status_code}: unexpected answer from TikTok"
    text = f"{msg or 'Unknown error'} ({code or 'no code'})"
    if code in HINTS:
        text += f"\n  {HINTS[code]}"
    return TikTokError(text, code)


def backoff(attempt):
    delay = min(2 ** attempt * 2, 60)
    print(f"  Temporary problem, retrying in {delay}s ({attempt + 1}/{MAX_RETRIES - 1})...")
    time.sleep(delay)


def token_request(app, **fields):
    try:
        resp = requests.post(f"{API}/oauth/token/", data={
            "client_key": app["client_key"], "client_secret": app["client_secret"], **fields}, timeout=60)
    except requests.RequestException as e:
        raise TikTokError(f"Network error while signing in ({type(e).__name__}).")
    error = api_error(resp)
    if error:
        raise error
    data, now = resp.json(), int(time.time())
    try:
        return {
            "open_id": data["open_id"],
            "scope": data.get("scope", ""),
            "access_token": data["access_token"],
            "expires_at": now + int(data["expires_in"]),
            "refresh_token": data["refresh_token"],
            "refresh_expires_at": now + int(data["refresh_expires_in"]),
        }
    except KeyError as e:
        raise TikTokError(f"TikTok's sign-in answer has no {e}.")


class TikTok:
    def __init__(self, app, token, token_path=None):
        self.app, self.token, self.token_path = app, token, token_path

    def has_scope(self, scope):
        return scope in self.token["scope"].replace(" ", ",").split(",")

    def refresh_if_needed(self):
        now = time.time()
        if self.token["expires_at"] - now > 300:
            return
        if self.token["refresh_expires_at"] <= now:
            raise TikTokError("The saved sign-in has expired. Run --setup again.")
        try:
            new = token_request(self.app, grant_type="refresh_token", refresh_token=self.token["refresh_token"])
        except TikTokError as e:
            raise TikTokError(f"Couldn't renew the sign-in: {e}\n  If this keeps happening, run --setup again.", e.code)
        # TikTok replaces the refresh token each time: save it before doing anything else.
        self.token.update(new)
        if self.token_path:
            write_json(self.token_path, self.token)

    def call(self, method, path, body=None, params=None, retry=True):
        """retry=False is for calls that create something, so a lost answer can't create it twice."""
        for attempt in range(MAX_RETRIES):
            self.refresh_if_needed()
            last = attempt == MAX_RETRIES - 1
            try:
                resp = requests.request(method, API + path, params=params, json=body, timeout=60, headers={
                    "Authorization": f"Bearer {self.token['access_token']}",
                    "Content-Type": "application/json; charset=UTF-8"})
            except requests.RequestException as e:
                if last or not retry:
                    raise TikTokError(f"Network error ({type(e).__name__}).")
                backoff(attempt)
                continue
            error = api_error(resp)
            if not error:
                return resp.json().get("data", {})
            if retry and not last and (resp.status_code == 429 or resp.status_code >= 500):
                backoff(attempt)
                continue
            raise error

    def account(self):
        user = self.call("GET", "/user/info/", params={"fields": "open_id,display_name"}).get("user", {})
        return {"open_id": user.get("open_id") or self.token["open_id"], "name": user.get("display_name", "?")}

    def creator_info(self):
        return self.call("POST", "/post/publish/creator_info/query/")

    def status(self, publish_id):
        return self.call("POST", "/post/publish/status/fetch/", {"publish_id": publish_id})


# --------------------------------------------------------------------------- #
# Sign-in (one token file per account)
# --------------------------------------------------------------------------- #

def ask(prompt, secret=False):
    return (getpass.getpass(prompt) if secret else input(prompt)).strip()


def load_app(interactive=False):
    """Client key and secret of your TikTok app, shared by all accounts (app.json next to upload.py)."""
    if APP_PATH.exists():
        try:
            app = read_json(APP_PATH)
            if app.get("client_key") and app.get("client_secret"):
                return app
        except (ValueError, AttributeError):
            pass
        if not interactive:
            sys.exit(f"{APP_PATH} is not valid. Delete it and run --setup again.")
    elif not interactive:
        sys.exit(f"No TikTok app saved in {APP_PATH}. Run: python upload.py --setup")
    app = {"client_key": ask("Client key: "), "client_secret": ask("Client secret (hidden): ", secret=True)}
    if not all(app.values()):
        sys.exit("Both the client key and the secret are needed. Nothing was saved.")
    return app


def wait_for_code(state, open_browser):
    """Run a small local web server until TikTok sends the browser back with a sign-in code."""
    result = {}

    class Handler(BaseHTTPRequestHandler):
        timeout = 10  # an idle browser connection must not block the server

        def do_GET(self):
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            ours = url.path.rstrip("/") == "/callback" and secrets.compare_digest(
                query.get("state", "").encode(), state.encode())
            if ours:
                result.update(query)
            text = "Done. You can close this tab and go back to the terminal." if ours else "Not found."
            self.send_response(200 if ours else 404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(text.encode())

        def log_message(self, *args):
            pass  # the default log would print the sign-in code

    try:
        server = HTTPServer(("127.0.0.1", REDIRECT_PORT), Handler)
    except OSError as e:
        raise TikTokError(f"Port {REDIRECT_PORT} is in use. Close the other program and try again ({e}).")
    with server:
        server.timeout = 1
        open_browser()
        deadline = time.time() + LOGIN_TIMEOUT
        while not result and time.time() < deadline:
            server.handle_request()
    if not result:
        raise TikTokError("No answer from the browser within 5 minutes. Nothing was saved.")
    if result.get("error") or not result.get("code"):
        reason = result.get("error_description") or result.get("error") or "no code received"
        raise TikTokError(f"TikTok did not complete the sign-in: {reason}. Nothing was saved.")
    return result["code"]


def account_matches(account, want):
    want = want.strip()
    return want == account["open_id"] or want.casefold() == account["name"].strip().casefold()


def setup(token_path, want=None, direct=False):
    print("Connect a TikTok account\n"
          "========================\n"
          "You need a TikTok developer app. See 'Setup' in README.md for the steps.\n")
    app = load_app(interactive=True)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    url = AUTH_URL + "?" + urlencode({
        "client_key": app["client_key"],
        "scope": ",".join(BASE_SCOPES + ([SCOPE_DIRECT] if direct else [])),
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "state": state,
        # TikTok's desktop sign-in wants hex here, not the usual base64url.
        "code_challenge": hashlib.sha256(verifier.encode()).hexdigest(),
        "code_challenge_method": "S256",
    })

    def open_browser():
        print("Opening TikTok in your browser. If nothing opens, go to this address:\n")
        print(url + "\n")
        print("Waiting for you to approve (Ctrl+C to cancel)...")
        webbrowser.open(url)

    code = wait_for_code(state, open_browser)
    token = token_request(app, grant_type="authorization_code", code=code,
                          redirect_uri=REDIRECT_URI, code_verifier=verifier)
    client = TikTok(app, token)
    account = client.account()
    if want and not account_matches(account, want):
        sys.exit(f"That is '{account['name']}', not '{want}'. Nothing was saved.\n"
                 "  Sign in to the right account on tiktok.com first, then run --setup again.")
    token["name"] = account["name"]
    write_json(APP_PATH, app)
    write_json(token_path, token)
    print(f"\nConnected to: {account['name']} ({account['open_id']})")
    print(f"Saved the sign-in to {token_path} (keep it and app.json private).")
    if not client.has_scope(SCOPE_DRAFT):
        print("Warning: permission to upload drafts was not granted.")
    if direct and not client.has_scope(SCOPE_DIRECT):
        print("Warning: permission to post directly was not granted.")


def connect(token_path, want=None):
    if not token_path.exists():
        sys.exit(f"No TikTok account connected at {token_path}.\n"
                 f"  Run: python upload.py --setup --token \"{token_path}\"")
    try:
        token = read_json(token_path)
        for key in ("open_id", "scope", "access_token", "expires_at", "refresh_token", "refresh_expires_at"):
            token[key]
    except (ValueError, KeyError, TypeError):
        sys.exit(f"{token_path} is not a valid token file. Run --setup again.")
    client = TikTok(load_app(), token, token_path)
    account = client.account()
    print(f"Connected to: {account['name']} ({account['open_id']})")
    if want and not account_matches(account, want):
        sys.exit(f"Stopped: this is not '{want}'. Nothing was uploaded.\n"
                 f"  The token at {token_path} belongs to '{account['name']}'.")
    return client, account


# --------------------------------------------------------------------------- #
# Video JSON
# --------------------------------------------------------------------------- #

def probe_seconds(path):
    """Video length using ffprobe, or None when it isn't installed or can't tell."""
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "-v", "error", "-show_entries", "format=duration",
                              "-of", "default=nw=1:nk=1", str(path)],
                             capture_output=True, text=True, timeout=60)
        return float(out.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def check_video(item, base):
    """Check one entry. Returns (video, errors)."""
    if not isinstance(item, dict):
        return None, ["must be a JSON object."]
    errors = []
    unknown = set(item) - VIDEO_KEYS
    if unknown:
        errors.append(f"unknown field(s) {', '.join(sorted(unknown))}. Allowed: {', '.join(sorted(VIDEO_KEYS))}.")

    video = {"file": None, "seconds": None}
    if not item.get("file") or not isinstance(item["file"], str):
        errors.append("'file' is required (path to the video).")
    else:
        path = Path(item["file"]).expanduser()
        path = path if path.is_absolute() else (base / path).resolve()
        if not path.is_file():
            errors.append(f"video not found: {path}")
        elif path.suffix.lower() not in MIME_TYPES:
            errors.append(f"{path.name} should be an .mp4, .mov or .webm file.")
        elif not path.stat().st_size:
            errors.append(f"{path.name} is empty.")
        else:
            video["file"], video["seconds"] = path, probe_seconds(path)

    caption = item.get("caption") or ""
    if isinstance(caption, list) and all(isinstance(x, str) for x in caption):
        caption = "\n".join(caption)
    if not isinstance(caption, str):
        errors.append("'caption' must be text or a list of lines.")
        caption = ""
    length = len(caption.encode("utf-16-le", "surrogatepass")) // 2
    if length > MAX_CAPTION:
        errors.append(f"caption is {length} characters; TikTok allows {MAX_CAPTION}.")
    video["caption"] = caption

    mode = video["mode"] = item.get("mode") or "draft"
    if mode not in ("draft", "direct"):
        errors.append("'mode' must be \"draft\" or \"direct\".")

    for key in BOOL_KEYS:
        value = item.get(key)
        if value is not None and not isinstance(value, bool):
            errors.append(f"'{key}' must be true or false.")
        video[key] = value is True
    cover = video["cover_ms"] = item.get("cover_ms")
    if cover is not None and (isinstance(cover, bool) or not isinstance(cover, int) or cover < 0):
        errors.append("'cover_ms' must be a whole number of milliseconds.")

    privacy = video["privacy"] = item.get("privacy")
    if privacy is not None and privacy not in list(PRIVACY):
        errors.append(f"'privacy' must be one of: {', '.join(PRIVACY)}.")
    elif mode == "direct" and privacy is None:
        errors.append(f"direct posts need a 'privacy': {', '.join(PRIVACY)}.")
    if mode == "direct" and video["branded_content"] and privacy == "private":
        errors.append("branded content can't be private (TikTok's rule).")
    video["ignored"] = [k for k in DIRECT_ONLY_KEYS if item.get(k)] if mode == "draft" else []
    return video, errors


def load_videos(path):
    """Read a JSON file (or a single video file). Exits, listing every problem, if anything is wrong."""
    if path.suffix.lower() in MIME_TYPES:
        items = [{"file": str(path)}]
    else:
        if not path.exists():
            sys.exit(f"File not found: {path}")
        try:
            data = read_json(path)
        except ValueError as e:
            sys.exit(f"{path.name} is not valid JSON: {e}")
        if isinstance(data, dict) and "videos" in data:
            data = data["videos"]
        items = data if isinstance(data, list) else [data]
        if not items:
            sys.exit(f"{path.name} has no videos in it.")

    videos, problems = [], []
    for n, item in enumerate(items, 1):
        where = f"Video {n}" if len(items) > 1 else "Video"
        video, errors = check_video(item, path.parent)
        problems += [f"{where}: {e}" for e in errors]
        videos.append(video)
        if video and video["ignored"]:
            print(f"Note: {where} is a draft, so you choose these in the TikTok app: {', '.join(video['ignored'])}.")
    if problems:
        print(f"Problems in {path.name}:")
        for p in problems:
            print(f"  - {p}")
        sys.exit(1)
    return videos


# --------------------------------------------------------------------------- #
# Upload
# --------------------------------------------------------------------------- #

def chunk_plan(size):
    """Return (chunk_size, [(first, last), ...]). The last chunk absorbs the remainder."""
    if size < 2 * CHUNK:
        return size, [(0, size - 1)]
    count = size // CHUNK
    return CHUNK, [(i * CHUNK, size - 1 if i == count - 1 else (i + 1) * CHUNK - 1) for i in range(count)]


def send_file(upload_url, path, size, chunks):
    mb, t0 = 1024 * 1024, time.time()
    with open(path, "rb") as f:
        for i, (first, last) in enumerate(chunks):
            f.seek(first)
            data = f.read(last - first + 1)
            if len(data) != last - first + 1:
                raise TikTokError(f"{path.name} changed while it was uploading.")
            for attempt in range(MAX_RETRIES):
                try:
                    resp = requests.put(upload_url, data=data, timeout=(30, 900), headers={
                        "Content-Type": MIME_TYPES[path.suffix.lower()],
                        "Content-Range": f"bytes {first}-{last}/{size}"})
                    if resp.ok:
                        break
                    problem, temporary = f"HTTP {resp.status_code}", resp.status_code == 429 or resp.status_code >= 500
                except requests.RequestException as e:
                    # Only the type: the full message contains the private upload address.
                    problem, temporary = type(e).__name__, True
                if not temporary or attempt == MAX_RETRIES - 1:
                    print()
                    raise TikTokError(f"Upload failed at part {i + 1} of {len(chunks)}: {problem}.")
                print(f"\n  Upload interrupted ({problem}).")
                backoff(attempt)
            done = last + 1
            speed = done / max(time.time() - t0, 0.001) / mb
            print(f"\r  Uploading {done * 100 / size:5.1f}%  {done / mb:7.1f} / {size / mb:.1f} MB  "
                  f"{speed:5.1f} MB/s", end="", flush=True)
    print()


def wait_until_done(client, publish_id, timeout=600):
    """Poll until TikTok finishes. Returns the final status data, or None if it is still working."""
    deadline, last = time.time() + timeout, None
    while time.time() < deadline:
        data = client.status(publish_id)
        status = data.get("status")
        if status != last:
            print(f"  Status: {status}")
            last = status
        if status == "FAILED":
            raise TikTokError(f"TikTok rejected the video: {data.get('fail_reason', 'no reason given')}")
        if status in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"):
            return data
        time.sleep(5)
    return None


def direct_post_info(video, creator):
    """Check the video against what this account may do right now, and build TikTok's post_info."""
    level = PRIVACY[video["privacy"]]
    options = creator.get("privacy_level_options", [])
    if level not in options:
        names = [k for k, v in PRIVACY.items() if v in options]
        raise TikTokError(f"privacy '{video['privacy']}' isn't available for this account. "
                          f"Available: {', '.join(names) or 'none'}.")
    limit = creator.get("max_video_post_duration_sec")
    if limit and video["seconds"] and video["seconds"] > limit:
        raise TikTokError(f"the video is {video['seconds']:.0f}s; this account can post up to {limit}s.")
    info = {
        "title": video["caption"],
        "privacy_level": level,
        "brand_organic_toggle": video["your_brand"],
        "brand_content_toggle": video["branded_content"],
        "is_aigc": video["ai_generated"],
    }
    for key, name in (("allow_comments", "comment"), ("allow_duet", "duet"), ("allow_stitch", "stitch")):
        blocked = creator.get(f"{name}_disabled", False)
        if video[key] and blocked:
            print(f"  Note: {name} is turned off in this account's settings, so it stays off.")
        info[f"disable_{name}"] = blocked or not video[key]
    if video["cover_ms"] is not None:
        info["video_cover_timestamp_ms"] = video["cover_ms"]
    return info


def confirm_direct(video, creator):
    """TikTok requires clear consent, with this wording, before an app posts for someone."""
    policy = "Branded Content Policy and Music Usage Confirmation" if video["branded_content"] \
        else "Music Usage Confirmation"
    print(f"\n  This posts to {creator.get('creator_nickname', '?')} "
          f"(@{creator.get('creator_username', '?')}) as {video['privacy']}.")
    if video["branded_content"] or video["your_brand"]:
        label = "Paid partnership" if video["branded_content"] else "Promotional content"
        print(f"  Your video will be labeled as '{label}'.")
    print(f"  By posting, you agree to TikTok's {policy}.")
    print("  https://www.tiktok.com/legal/page/global/music-usage-confirmation/en")
    if video["branded_content"]:
        print("  https://www.tiktok.com/legal/page/global/bc-policy/en")


def upload_video(client, video, token_path, yes=False):
    """Returns 'done', 'processing' or 'skipped'."""
    path, direct = video["file"], video["mode"] == "direct"
    size = path.stat().st_size
    chunk_size, chunks = chunk_plan(size)
    body = {"source_info": {"source": "FILE_UPLOAD", "video_size": size,
                            "chunk_size": chunk_size, "total_chunk_count": len(chunks)}}
    if direct:
        creator = client.creator_info()
        body["post_info"] = direct_post_info(video, creator)
        confirm_direct(video, creator)
        if not yes:
            print("  Post it? [y/N]")  # a full line, so it also shows when a script passes our output on
            if ask("  > ").lower() not in ("y", "yes"):
                print("  Skipped.")
                return "skipped"

    endpoint = "/post/publish/video/init/" if direct else "/post/publish/inbox/video/init/"
    start = client.call("POST", endpoint, body, retry=False)
    publish_id = start["publish_id"]
    print(f"  Publish id: {publish_id}")
    send_file(start["upload_url"], path, size, chunks)

    print("  Uploaded. TikTok is processing it (this can take a few minutes)...")
    later = f"python upload.py --status \"{publish_id}\" --token \"{token_path}\""
    try:
        final = wait_until_done(client, publish_id)
    except TikTokError as e:
        if str(e).startswith("TikTok rejected"):
            raise
        print(f"  Couldn't read the status: {e}")
        final = None
    if final is None:
        print(f"  Uploaded, still processing. Don't upload it again; check with:\n  {later}")
        return "processing"
    if direct:
        print("  Posted.")
        for post_id in final.get("publicaly_available_post_id") or []:  # TikTok's own spelling
            print(f"  Link: https://www.tiktok.com/@{creator.get('creator_username', '')}/video/{post_id}")
    else:
        print("  Draft sent. Open the TikTok app, tap the notification in your Inbox, and post it from there.")
        if video["caption"]:
            print("  TikTok doesn't accept captions with drafts. Paste this one in the app:\n")
            print(video["caption"] + "\n")
    return "done"


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def describe(video):
    length = f", {video['seconds']:.0f}s" if video["seconds"] else ""
    lines = [f"  File:    {video['file']} ({video['file'].stat().st_size / 1024 / 1024:.1f} MB{length})",
             f"  Mode:    {video['mode']}",
             f"  Caption: {(video['caption'].splitlines() or ['(none)'])[0]}"]
    if video["mode"] == "direct":
        lines.append(f"  Privacy: {video['privacy']}")
        lines.append("  Options: " + (", ".join(k for k in BOOL_KEYS if video[k]) or "none"))
    return "\n".join(lines)


def check_scopes(client, videos):
    for mode, scope, extra in (("draft", SCOPE_DRAFT, ""), ("direct", SCOPE_DIRECT, " --direct")):
        if any(v["mode"] == mode for v in videos) and not client.has_scope(scope):
            raise TikTokError(f"This sign-in has no permission for {mode} uploads ({scope}). Run --setup{extra} again.")


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")  # captions often have emoji
    parser = argparse.ArgumentParser(description="Upload videos to TikTok.")
    parser.add_argument("file", nargs="?", default=str(DEFAULT_VIDEO_JSON),
                        help="JSON file describing the video(s), or one video file (default: video.json)")
    parser.add_argument("--token", default=str(DEFAULT_TOKEN_PATH), metavar="PATH",
                        help="account token file to use (default: token.json next to upload.py)")
    parser.add_argument("--account", metavar="NAME_OR_ID",
                        help="stop if the token isn't for this account (exact display name or id)")
    parser.add_argument("--setup", "--login", dest="setup", action="store_true",
                        help="connect a TikTok account and save it to --token")
    parser.add_argument("--direct", action="store_true",
                        help="with --setup: also ask for permission to post directly")
    parser.add_argument("--dry-run", action="store_true", help="check the videos and the account, upload nothing")
    parser.add_argument("--check", action="store_true", help="only check the JSON file (no sign-in)")
    parser.add_argument("--whoami", action="store_true", help="show which account the token belongs to")
    parser.add_argument("--status", metavar="PUBLISH_ID", help="show the status of an upload")
    parser.add_argument("--yes", action="store_true", help="don't ask before each direct post")
    args = parser.parse_args()
    if args.direct and not args.setup:
        parser.error("--direct goes with --setup. To post directly, put \"mode\": \"direct\" in the JSON file.")
    token_path = Path(args.token).expanduser().resolve()

    try:
        if args.setup:
            return setup(token_path, args.account, args.direct)
        if args.whoami or args.status:
            client, _ = connect(token_path, args.account)
            if args.status:
                print(json.dumps(client.status(args.status), indent=2))
            return

        videos = load_videos(Path(args.file).expanduser().resolve())
        if args.check:
            print(f"OK: {len(videos)} video(s) ready to upload.")
            return
        client, account = connect(token_path, args.account)
        check_scopes(client, videos)

        if args.dry_run:
            for i, video in enumerate(videos, 1):
                print(f"\n[{i}/{len(videos)}] -> '{account['name']}'\n{describe(video)}")
                if video["mode"] == "direct":
                    direct_post_info(video, client.creator_info())
            print(f"\nDry run: {len(videos)} video(s) ready for '{account['name']}', nothing uploaded.")
            return

        results = []
        for i, video in enumerate(videos, 1):
            print(f"\n[{i}/{len(videos)}] {video['file'].name} -> '{account['name']}' ({video['mode']})")
            try:
                results.append(upload_video(client, video, token_path, args.yes))
            except (TikTokError, OSError) as e:
                results.append("failed")
                print(f"  Failed: {e}")
        print("\nFinished: " + ", ".join(f"{results.count(r)} {r}" for r in dict.fromkeys(results)) + ".")
        sys.exit(1 if "failed" in results else 0)
    except TikTokError as e:
        sys.exit(f"Error: {e}")
    except KeyboardInterrupt:
        sys.exit("\nCancelled.")
    except EOFError:
        sys.exit("\nThis needs keyboard input. Run it in a terminal (or add --yes for direct posts).")


if __name__ == "__main__":
    main()
