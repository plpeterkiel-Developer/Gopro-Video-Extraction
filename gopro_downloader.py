#!/usr/bin/env python3
"""
GoPro Cloud Downloader
----------------------
Downloads all media (videos and photos) from your GoPro Plus cloud storage.

Authentication uses the OAuth2 password grant flow against the GoPro API.
The client credentials are the public credentials embedded in GoPro's own apps.

Usage:
    python gopro_downloader.py --username you@email.com --password yourpass
    python gopro_downloader.py --username you@email.com --password yourpass --type Video
    python gopro_downloader.py --username you@email.com --password yourpass --output ./my-gopro-files
    python gopro_downloader.py --username you@email.com --password yourpass --workers 4
    python gopro_downloader.py --username you@email.com --password yourpass --date-from 2024-01-01
"""

import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Generator, Optional

import requests
from requests.adapters import HTTPAdapter
from tqdm import tqdm
from urllib3.util.retry import Retry


# ---------------------------------------------------------------------------
# GoPro API constants (public credentials embedded in GoPro's official apps)
# ---------------------------------------------------------------------------
TOKEN_URL = "https://api.gopro.com/v1/oauth2/token"
MEDIA_SEARCH_URL = "https://api.gopro.com/media/search"
MEDIA_DOWNLOAD_URL = "https://api.gopro.com/media/{media_id}/download"

CLIENT_ID = "71611e67ea968cfacf45e2b6936c81156fcf5dbe553a2bf2d342da1562d05f46"
CLIENT_SECRET = "3863c9b438c07b82f39ab3eeeef9c24fefa50c6856253e3f1d37e0e3b1ead68d"
OAUTH_SCOPE = "root root:channels public me upload media_library_beta live"

MEDIA_FIELDS = (
    "captured_at,created_at,file_size,filename,id,moments_count,"
    "ready_to_view,source_duration,type,token,width,height,camera_model"
)

ACCEPT_HEADER = "application/vnd.gopro.jk.media+json; version=2.0.0"
PER_PAGE = 100
CHUNK_SIZE = 1024 * 1024  # 1 MB download chunks
MAX_RETRIES = 4
BACKOFF_FACTOR = 2  # seconds

# Variation label priority — highest quality first
VARIATION_PRIORITY = ["source", "baked_source", "high_res_proxy_mp4", "mp4_low"]

# Extension fallbacks by media type when filename is absent
_TYPE_EXT = {"Video": ".mp4", "Photo": ".jpg", "TimeLapse": ".jpg"}


# ---------------------------------------------------------------------------
# HTTP session helpers
# ---------------------------------------------------------------------------

def build_session(token: Optional[str] = None) -> requests.Session:
    """Return a requests Session with retry logic and optional Bearer token."""
    session = requests.Session()
    retry = Retry(
        total=MAX_RETRIES,
        backoff_factor=BACKOFF_FACTOR,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST", "HEAD"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)

    if token:
        session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": ACCEPT_HEADER,
        })
    return session


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def authenticate(username: str, password: str) -> dict:
    """
    Perform OAuth2 password grant and return the full token response dict.
    Keys include: access_token, refresh_token, expires_in, token_type.

    Uses application/x-www-form-urlencoded as required by the OAuth2 spec
    and confirmed by all known working GoPro cloud client implementations.
    """
    session = build_session()
    payload = {
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "password",
        "scope": OAUTH_SCOPE,
        "username": username,
        "password": password,
    }
    print("Authenticating with GoPro cloud...")
    # OAuth2 spec requires application/x-www-form-urlencoded — use data=, not json=
    response = session.post(TOKEN_URL, data=payload, timeout=30)

    if response.status_code == 401:
        sys.exit("Authentication failed: invalid username or password.")
    if not response.ok:
        sys.exit(
            f"Authentication failed: HTTP {response.status_code} — {response.text}"
        )

    token_data = response.json()
    if "access_token" not in token_data:
        sys.exit(f"Unexpected token response: {token_data}")

    # Record when the token was obtained so we can refresh proactively
    token_data["_obtained_at"] = datetime.now(timezone.utc).isoformat()
    print("Authentication successful.")
    return token_data


def refresh_access_token(token_data: dict) -> dict:
    """Exchange a refresh token for a new access token."""
    session = build_session()
    payload = {
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "refresh_token",
        "refresh_token": token_data["refresh_token"],
    }
    response = session.post(TOKEN_URL, data=payload, timeout=30)
    response.raise_for_status()
    new_data = response.json()
    new_data["_obtained_at"] = datetime.now(timezone.utc).isoformat()
    return new_data


def token_is_expiring(token_data: dict, margin_seconds: int = 300) -> bool:
    """Return True if the token will expire within `margin_seconds`."""
    obtained_at_str = token_data.get("_obtained_at")
    expires_in = token_data.get("expires_in")
    if not obtained_at_str or not expires_in:
        return False
    obtained_at = datetime.fromisoformat(obtained_at_str)
    age = (datetime.now(timezone.utc) - obtained_at).total_seconds()
    return age >= (expires_in - margin_seconds)


def ensure_fresh_token(token_data: dict, session: requests.Session) -> dict:
    """
    Refresh the token if it is close to expiry, updating the session headers
    in-place. Returns the (possibly refreshed) token_data dict.
    """
    if token_data.get("refresh_token") and token_is_expiring(token_data):
        print("Access token expiring soon — refreshing...")
        try:
            token_data = refresh_access_token(token_data)
            session.headers["Authorization"] = f"Bearer {token_data['access_token']}"
            print("Token refreshed.")
        except requests.RequestException as exc:
            print(f"[WARN] Token refresh failed: {exc}. Continuing with existing token.")
    return token_data


# ---------------------------------------------------------------------------
# Media listing
# ---------------------------------------------------------------------------

def iter_media(
    session: requests.Session,
    media_type: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    token_data: Optional[dict] = None,
) -> Generator[dict, None, None]:
    """
    Yield every media item from GoPro cloud, handling pagination automatically.

    Args:
        session:    Authenticated requests.Session.
        media_type: "Video", "Photo", or None for all.
        date_from:  ISO date string "YYYY-MM-DD" (inclusive lower bound on captured_at).
        date_to:    ISO date string "YYYY-MM-DD" (inclusive upper bound on captured_at).
        token_data: Token dict for proactive refresh during long listings.
    """
    page = 1
    total_pages = None

    while True:
        # Refresh token proactively before each page request
        if token_data:
            token_data = ensure_fresh_token(token_data, session)

        params = {
            "fields": MEDIA_FIELDS,
            "order_by": "captured_at",
            "per_page": PER_PAGE,
            "page": page,
            # Only fetch media that is fully processed and ready to view/download
            "processing_states": "ready",
        }
        if media_type:
            params["type"] = media_type

        response = session.get(MEDIA_SEARCH_URL, params=params, timeout=30)
        response.raise_for_status()
        data = response.json()

        pages_info = data.get("_pages", {})
        if total_pages is None:
            total_pages = pages_info.get("total_pages", 1)
            total_count = pages_info.get("total_items", "?")
            print(f"Found {total_count} items across {total_pages} pages.")

        items = data.get("_embedded", {}).get("media", [])
        for item in items:
            # Apply optional date filters client-side (the API has no server-side date params)
            if date_from or date_to:
                captured = item.get("captured_at", "")
                if captured:
                    item_date = captured[:10]  # "YYYY-MM-DD"
                    if date_from and item_date < date_from:
                        continue
                    if date_to and item_date > date_to:
                        continue
            yield item

        if page >= total_pages:
            break
        page += 1


# ---------------------------------------------------------------------------
# Download helpers
# ---------------------------------------------------------------------------

def get_download_urls(session: requests.Session, media_id: str) -> Optional[tuple[str, str]]:
    """
    Fetch the (get_url, head_url) for the best available source variation.

    The GoPro API returns a separate `head` field alongside `url` for each
    variation. The `head` URL is the correct one to use for HEAD requests
    (file size checks / resume support) and differs from the GET URL.

    Returns None if no downloadable URL is found.
    """
    url = MEDIA_DOWNLOAD_URL.format(media_id=media_id)
    try:
        response = session.get(url, timeout=30)
        response.raise_for_status()
    except requests.RequestException as exc:
        print(f"  [WARN] Could not get download info for {media_id}: {exc}")
        return None

    embedded = response.json().get("_embedded", {})
    variations = embedded.get("variations", [])

    # Select the best variation by priority label
    selected = None
    for label in VARIATION_PRIORITY:
        selected = next((v for v in variations if v.get("label") == label), None)
        if selected:
            break

    # Fall back to any variation with a URL
    if not selected:
        selected = next((v for v in variations if v.get("url")), None)

    if selected:
        get_url = selected.get("url", "")
        head_url = selected.get("head", get_url)  # fall back to get_url if head absent
        if get_url:
            return get_url, head_url

    # Last resort: use the files list
    files = embedded.get("files", [])
    if files:
        get_url = files[0].get("url", "")
        head_url = files[0].get("head", get_url)
        if get_url:
            return get_url, head_url

    return None


def download_file(
    get_url: str,
    head_url: str,
    dest_path: Path,
    desc: str = "",
) -> bool:
    """
    Stream-download a file to dest_path.
    Returns True on success, False on failure.

    Uses `head_url` (the dedicated HEAD endpoint from the API response) to
    check the remote file size and support resuming partial downloads.
    Pre-signed S3 URLs do not require auth headers.
    """
    dl_session = build_session()  # no auth needed for pre-signed URLs

    # Use the dedicated head_url to get the remote file size
    remote_size = 0
    try:
        head = dl_session.head(head_url, timeout=15, allow_redirects=True)
        remote_size = int(head.headers.get("Content-Length", 0))
    except requests.RequestException:
        pass  # proceed without size info

    # Skip if already fully downloaded
    if dest_path.exists() and remote_size and dest_path.stat().st_size == remote_size:
        return True  # already complete, nothing to do

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")

    # Resume a partial download if the server supports Range requests
    resume_pos = 0
    if tmp_path.exists():
        resume_pos = tmp_path.stat().st_size

    headers = {}
    if resume_pos:
        headers["Range"] = f"bytes={resume_pos}-"

    try:
        response = dl_session.get(get_url, headers=headers, stream=True, timeout=60)
        if response.status_code == 416:
            # Range not satisfiable — .part file is already the full file
            tmp_path.rename(dest_path)
            return True
        response.raise_for_status()

        mode = "ab" if resume_pos and response.status_code == 206 else "wb"
        total = remote_size or int(response.headers.get("Content-Length", 0))

        with open(tmp_path, mode) as fh, tqdm(
            total=total,
            initial=resume_pos if mode == "ab" else 0,
            unit="B",
            unit_scale=True,
            unit_divisor=1024,
            desc=desc[:40],
            leave=False,
        ) as bar:
            for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                if chunk:
                    fh.write(chunk)
                    bar.update(len(chunk))

        tmp_path.rename(dest_path)
        return True

    except requests.RequestException as exc:
        print(f"\n  [ERROR] Download failed for {desc}: {exc}")
        return False


# ---------------------------------------------------------------------------
# Core download logic
# ---------------------------------------------------------------------------

def _fallback_filename(item: dict) -> str:
    """Build a filename from media ID + type when the API provides no filename."""
    media_id = item["id"]
    media_type = item.get("type", "")
    ext = _TYPE_EXT.get(media_type, ".bin")
    return f"{media_id}{ext}"


def download_all(
    session: requests.Session,
    token_data: dict,
    output_dir: Path,
    media_type: Optional[str],
    date_from: Optional[str],
    date_to: Optional[str],
    workers: int,
    dry_run: bool,
) -> None:
    """Enumerate all media and download each item."""
    output_dir.mkdir(parents=True, exist_ok=True)

    print("Fetching media list from GoPro cloud...")
    items = list(iter_media(session, media_type, date_from, date_to, token_data))

    if not items:
        print("No media found matching the given filters.")
        return

    print(f"\n{len(items)} item(s) to download → {output_dir}\n")

    if dry_run:
        print("[Dry-run] Files that would be downloaded:")
        for item in items:
            name = item.get("filename") or _fallback_filename(item)
            print(f"  {name}  ({item.get('type', '?')})")
        return

    skipped = 0
    failed = 0
    downloaded = 0

    def process_item(item: dict) -> tuple[str, bool, bool]:
        """Returns (filename, was_skipped, success)."""
        media_id = item["id"]
        filename = item.get("filename") or _fallback_filename(item)

        # Organise into subdirectories by capture month
        captured = item.get("captured_at", "")
        date_prefix = captured[:7] if captured else "unknown"  # "YYYY-MM"
        dest_path = output_dir / date_prefix / filename

        # Fast-path skip: if the file exists and its size matches what we know from
        # the media index, we can skip the download-info API call entirely.
        known_size = item.get("file_size", 0)
        if dest_path.exists() and known_size and dest_path.stat().st_size == known_size:
            return filename, True, True

        # Refresh token before the download-info call if needed
        ensure_fresh_token(token_data, session)

        urls = get_download_urls(session, media_id)
        if not urls:
            return filename, False, False

        get_url, head_url = urls
        success = download_file(get_url, head_url, dest_path, desc=filename)
        return filename, False, success

    with tqdm(total=len(items), unit="file", desc="Overall progress") as overall_bar:
        if workers == 1:
            for item in items:
                filename, was_skipped, success = process_item(item)
                if was_skipped:
                    skipped += 1
                elif success:
                    downloaded += 1
                else:
                    failed += 1
                overall_bar.update(1)
        else:
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = {executor.submit(process_item, item): item for item in items}
                for future in as_completed(futures):
                    filename, was_skipped, success = future.result()
                    if was_skipped:
                        skipped += 1
                    elif success:
                        downloaded += 1
                    else:
                        failed += 1
                    overall_bar.update(1)

    print(
        f"\nDone. Downloaded: {downloaded}  |  Skipped (already exist): {skipped}"
        f"  |  Failed: {failed}"
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download all media from GoPro Plus cloud storage.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    auth_group = parser.add_argument_group("Authentication")
    auth_group.add_argument(
        "--username", "-u",
        help="GoPro account email address. Falls back to GOPRO_USERNAME env var.",
    )
    auth_group.add_argument(
        "--password", "-p",
        help="GoPro account password. Falls back to GOPRO_PASSWORD env var.",
    )

    filter_group = parser.add_argument_group("Filters")
    filter_group.add_argument(
        "--type", "-t",
        choices=["Video", "Photo", "All"],
        default="All",
        dest="media_type",
        help="Media type to download (default: All).",
    )
    filter_group.add_argument(
        "--date-from",
        metavar="YYYY-MM-DD",
        help="Only download media captured on or after this date.",
    )
    filter_group.add_argument(
        "--date-to",
        metavar="YYYY-MM-DD",
        help="Only download media captured on or before this date.",
    )

    output_group = parser.add_argument_group("Output")
    output_group.add_argument(
        "--output", "-o",
        default="./gopro-downloads",
        metavar="DIR",
        help="Destination directory (default: ./gopro-downloads).",
    )
    output_group.add_argument(
        "--workers", "-w",
        type=int,
        default=2,
        metavar="N",
        help="Number of parallel download threads (default: 2).",
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List files that would be downloaded without actually downloading them.",
    )
    parser.add_argument(
        "--save-token",
        metavar="FILE",
        help="Save the OAuth2 token to a JSON file for later reuse.",
    )
    parser.add_argument(
        "--load-token",
        metavar="FILE",
        help="Load a previously saved OAuth2 token instead of logging in.",
    )

    return parser.parse_args()


def validate_date(value: Optional[str], name: str) -> None:
    if value is None:
        return
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        sys.exit(f"Invalid {name}: '{value}'. Expected format: YYYY-MM-DD")


def main() -> None:
    args = parse_args()

    username = args.username or os.environ.get("GOPRO_USERNAME")
    password = args.password or os.environ.get("GOPRO_PASSWORD")

    validate_date(args.date_from, "--date-from")
    validate_date(args.date_to, "--date-to")

    if args.load_token:
        with open(args.load_token) as fh:
            token_data = json.load(fh)
        print(f"Loaded token from {args.load_token}")
    else:
        if not username or not password:
            sys.exit(
                "Credentials required. Provide --username/--password or set "
                "GOPRO_USERNAME and GOPRO_PASSWORD environment variables."
            )
        token_data = authenticate(username, password)

    if args.save_token:
        with open(args.save_token, "w") as fh:
            json.dump(token_data, fh, indent=2)
        print(f"Token saved to {args.save_token}")

    session = build_session(token=token_data["access_token"])
    media_type = None if args.media_type == "All" else args.media_type

    download_all(
        session=session,
        token_data=token_data,
        output_dir=Path(args.output),
        media_type=media_type,
        date_from=args.date_from,
        date_to=args.date_to,
        workers=args.workers,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
