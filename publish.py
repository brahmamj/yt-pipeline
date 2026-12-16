"""Thursday publish job for Scale & Deploy.

Reads every week folder in the Drive "approved" folder, uploads the full video
and the Short to YouTube as PRIVATE with a scheduled publish time (publishAt),
then moves the week folder to "published".

Runs in GitHub Actions. Reads these environment variables (GitHub secrets):
  GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN
  DRIVE_APPROVED_ID, DRIVE_PUBLISHED_ID
  YOUTUBE_REFRESH_TOKEN (optional): when the channel is on a different Google
  account than the Drive folders. Made by: get_github_token.py --youtube

Token scopes: youtube.upload and drive.file only. drive.file means this job only
sees files and folders that the laptop build created (same OAuth client).

Safe to re-run: after each upload it writes result.json into the week folder,
so a second run skips videos that are already uploaded.

  python publish.py            # do it
  python publish.py --dry-run  # only show what it would do
"""
import argparse
import datetime as dt
import io
import json
import os
import random
import sys
import tempfile
import time
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload, MediaIoBaseUpload

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/drive.file",
]
FOLDER = "application/vnd.google-apps.folder"
MIN_LEAD = dt.timedelta(minutes=30)  # a past publishAt would publish at once
RETRY = {500, 502, 503, 504}


def env(name):
    value = os.environ.get(name)
    if not value:
        sys.exit(f"Missing environment variable {name}")
    return value


def credentials(refresh_token, scopes):
    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=env("GOOGLE_CLIENT_ID"),
        client_secret=env("GOOGLE_CLIENT_SECRET"),
        scopes=scopes,
    )
    creds.refresh(Request())  # fails here if the token was revoked or expired
    return creds


# ---------- Drive helpers ----------

def children(drive, folder_id):
    q = f"'{folder_id}' in parents and trashed = false"
    items, token = [], None
    while True:
        r = drive.files().list(q=q, fields="nextPageToken, files(id, name, mimeType)",
                               pageToken=token, pageSize=100).execute()
        items += r.get("files", [])
        token = r.get("nextPageToken")
        if not token:
            return items


def download(drive, file_id, dest):
    with open(dest, "wb") as f:
        dl = MediaIoBaseDownload(f, drive.files().get_media(fileId=file_id), chunksize=16 * 1024 * 1024)
        done = False
        while not done:
            _, done = dl.next_chunk()


def read_json(drive, file_id):
    buf = io.BytesIO()
    dl = MediaIoBaseDownload(buf, drive.files().get_media(fileId=file_id))
    done = False
    while not done:
        _, done = dl.next_chunk()
    return json.loads(buf.getvalue().decode("utf-8"))


def write_result(drive, folder_id, files, result):
    media = MediaIoBaseUpload(io.BytesIO(json.dumps(result, indent=2).encode()), mimetype="application/json")
    if "result.json" in files:
        drive.files().update(fileId=files["result.json"]["id"], media_body=media).execute()
    else:
        f = drive.files().create(body={"name": "result.json", "parents": [folder_id]},
                                 media_body=media, fields="id").execute()
        files["result.json"] = {"id": f["id"]}


# ---------- YouTube helpers ----------

def parse_time(value):
    t = dt.datetime.fromisoformat(value)
    if t.tzinfo is None:
        raise ValueError(f"publish time needs a time zone, e.g. +05:30: {value}")
    return t


def insert_video(youtube, path, part, publish_at, defaults):
    body = {
        "snippet": {
            "title": part["title"],
            "description": part.get("description", ""),
            "tags": part.get("tags", []),
            "categoryId": str(defaults.get("category_id", "28")),
            "defaultLanguage": defaults.get("language", "en"),
            "defaultAudioLanguage": defaults.get("language", "en"),
        },
        "status": {
            "privacyStatus": "private",  # must be private for publishAt
            "publishAt": publish_at.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
            "selfDeclaredMadeForKids": bool(defaults.get("made_for_kids", False)),
            "containsSyntheticMedia": bool(defaults.get("contains_synthetic_media", False)),
        },
    }
    media = MediaFileUpload(str(path), chunksize=16 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response, retries = None, 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                print(f"  uploaded {int(status.progress() * 100)}%")
        except HttpError as e:
            if e.resp.status not in RETRY or retries >= 5:
                raise
            retries += 1
            time.sleep(2 ** retries + random.random())
    return response["id"]


def set_thumbnail(youtube, video_id, path):
    for _ in range(20):  # wait for processing, max ~7 min
        items = youtube.videos().list(part="processingDetails", id=video_id).execute().get("items", [])
        state = items[0].get("processingDetails", {}).get("processingStatus") if items else None
        if state in ("succeeded", "failed", "terminated"):
            break
        time.sleep(20)
    youtube.thumbnails().set(videoId=video_id, media_body=MediaFileUpload(str(path))).execute()


# ---------- one week ----------

def publish_week(drive, youtube, week, published_id, approved_id, dry_run):
    name, folder_id = week["name"], week["id"]
    print(f"\n== {name} ==")
    files = {f["name"]: f for f in children(drive, folder_id)}
    for needed in ("metadata.json", "full.mp4", "short.mp4"):
        if needed not in files:
            raise RuntimeError(f"{name}: {needed} is missing")
    meta = read_json(drive, files["metadata.json"]["id"])
    result = read_json(drive, files["result.json"]["id"]) if "result.json" in files else {}

    full_at = parse_time(meta["publish_at"])
    short_at = parse_time(meta["short"].get("publish_at", meta["publish_at"]))
    now = dt.datetime.now(dt.timezone.utc)
    for label, t in (("full", full_at), ("short", short_at)):
        if label not in result and t - now < MIN_LEAD:
            raise RuntimeError(f"{name}: {label} publish time {t.isoformat()} is past or too soon. "
                               "Fix publish_at in the inbox metadata.json and rebuild that week on the laptop (build.py --week).")

    print(f"  full  -> '{meta['full']['title']}' at {full_at.isoformat()}")
    print(f"  short -> '{meta['short']['title']}' at {short_at.isoformat()}")
    if dry_run:
        print("  dry run: nothing uploaded")
        return

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        if "full" not in result:
            path = tmp / "full.mp4"
            download(drive, files["full.mp4"]["id"], path)
            vid = insert_video(youtube, path, meta["full"], full_at, meta)
            result["full"] = vid
            write_result(drive, folder_id, files, result)
            print(f"  full uploaded: https://studio.youtube.com/video/{vid}/edit")
            thumb = meta["full"].get("thumbnail", "thumbnail.png")
            if thumb in files:
                try:
                    tpath = tmp / thumb
                    download(drive, files[thumb]["id"], tpath)
                    set_thumbnail(youtube, vid, tpath)
                    print("  thumbnail set")
                except HttpError as e:  # e.g. channel not verified for custom thumbnails
                    print(f"  WARNING: thumbnail not set ({e.resp.status}). Set it in Studio.")

        if "short" not in result:
            short = dict(meta["short"])
            short["description"] = short.get("description", "").replace(
                "{full_url}", f"https://youtu.be/{result['full']}")
            path = tmp / "short.mp4"
            download(drive, files["short.mp4"]["id"], path)
            vid = insert_video(youtube, path, short, short_at, meta)
            result["short"] = vid
            write_result(drive, folder_id, files, result)
            print(f"  short uploaded: https://studio.youtube.com/video/{vid}/edit")

    drive.files().update(fileId=folder_id, addParents=published_id,
                         removeParents=approved_id, fields="id").execute()
    print("  moved to published")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    # Drive: the account the laptop build uses. YouTube: the channel's account when it is
    # a different Google account (YOUTUBE_REFRESH_TOKEN); otherwise the same token.
    drive_token = env("GOOGLE_REFRESH_TOKEN")
    yt_token = os.environ.get("YOUTUBE_REFRESH_TOKEN") or drive_token
    drive = build("drive", "v3", credentials=credentials(drive_token, SCOPES[1:]))
    youtube = build("youtube", "v3", credentials=credentials(yt_token, SCOPES[:1]))
    approved, published = env("DRIVE_APPROVED_ID"), env("DRIVE_PUBLISHED_ID")

    weeks = sorted((f for f in children(drive, approved) if f["mimeType"] == FOLDER), key=lambda f: f["name"])
    if not weeks:
        print("Nothing in approved. Nothing to do.")
        return

    failed = []
    for week in weeks:
        try:
            publish_week(drive, youtube, week, published, approved, args.dry_run)
        except Exception as e:  # keep going with other weeks, fail the job at the end
            print(f"  FAILED: {e}")
            failed.append(week["name"])
    if failed:
        sys.exit(f"Failed weeks: {', '.join(failed)}")


if __name__ == "__main__":
    main()
