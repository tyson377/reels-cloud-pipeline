import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
import requests

ORG_ID = "6af95805b734c24f5ae61d9f"
IG_CHANNEL_ID = "6af9587bece6dfde5fce6fbd"
FB_CHANNEL_ID = "6b0bd6658541f09ecbe0f62f"
MANIFEST_FILE = "schedule_manifest.json"
BUFFER_API_URL = "https://api.buffer.com"
SLOT_HOUR_UTC = 11  # 04:30 PM IST


def gql_buffer(api_key: str, query: str, variables: dict | None = None) -> dict:
    payload = {"query": query}
    if variables is not None:
        payload["variables"] = variables
    resp = requests.post(
        BUFFER_API_URL,
        json=payload,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def get_live_buffer_posts(api_key: str) -> dict[str, list[dict]]:
    q = """
    query($input: PostsInput!) {
      posts(input: $input, first: 100) {
        edges {
          node {
            id
            status
            dueAt
            text
            channelId
          }
        }
      }
    }
    """
    by_channel: dict[str, list[dict]] = {}
    for status in ("scheduled", "sending", "sent"):
        res = gql_buffer(api_key, q, {"input": {"organizationId": ORG_ID, "filter": {"status": [status]}}})
        for edge in ((res.get("data") or {}).get("posts") or {}).get("edges") or []:
            node = edge["node"]
            by_channel.setdefault(node["channelId"], []).append(node)
    return by_channel


def find_existing_post(posts: list[dict], title: str, target_date: str) -> dict | None:
    norm_title = re.sub(r"[^\w\s]", "", title.lower()).strip()
    for p in posts:
        if p.get("status") not in ("scheduled", "sending", "sent"):
            continue
        if (p.get("dueAt") or "")[:10] == target_date:
            return p
        txt = re.sub(r"[^\w\s]", "", (p.get("text") or "").lower())
        if norm_title and norm_title in txt:
            return p
    return None


def create_buffer_post(
    api_key: str,
    channel_id: str,
    service: str,
    video_url: str,
    caption: str,
    due_at_iso: str | None,
) -> tuple[str | None, str | None]:
    mutation = """
    mutation CreatePost($input: CreatePostInput!) {
      createPost(input: $input) {
        ... on PostActionSuccess { post { id status dueAt } }
        ... on InvalidInputError { message }
        ... on LimitReachedError { message }
        ... on UnexpectedError { message }
      }
    }
    """
    meta = (
        {"instagram": {"type": "reel", "shouldShareToFeed": True}}
        if service == "instagram"
        else {"facebook": {"type": "reel"}}
    )
    post_input = {
        "channelId": channel_id,
        "mode": "customScheduled" if due_at_iso else "shareNow",
        "schedulingType": "automatic",
        "needsApproval": False,
        "text": caption,
        "assets": [{"video": {"url": video_url, "metadata": {"thumbnailOffset": 1500}}}],
        "metadata": meta,
    }
    if due_at_iso:
        post_input["dueAt"] = due_at_iso

    res = gql_buffer(api_key, mutation, {"input": post_input})
    cp = (res.get("data") or {}).get("createPost") or {}
    if cp.get("post"):
        return cp["post"]["id"], None
    return None, cp.get("message") or str(res)


def main():
    api_key = os.environ.get("BUFFER_API_KEY")
    if not api_key:
        print("[ERROR] BUFFER_API_KEY not set!")
        sys.exit(1)

    with open(MANIFEST_FILE, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    live_posts = get_live_buffer_posts(api_key)
    ig_posts = live_posts.get(IG_CHANNEL_ID, [])
    fb_posts = live_posts.get(FB_CHANNEL_ID, [])

    now_utc = datetime.now(timezone.utc)
    today_str = now_utc.strftime("%Y-%m-%d")

    used_dates = set()
    latest_dt = now_utc.replace(hour=SLOT_HOUR_UTC, minute=0, second=0, microsecond=0)
    for item in manifest.values():
        if item.get("style") == "Zack D 3D" and item.get("due_at"):
            used_dates.add(item["due_at"][:10])
            dt = datetime.fromisoformat(item["due_at"].replace("Z", "+00:00"))
            if dt > latest_dt:
                latest_dt = dt

    pending = [
        (k, v) for k, v in manifest.items()
        if v.get("style") == "Zack D 3D" and not v.get("published")
    ]
    pending.sort(key=lambda x: x[1].get("due_at", "9999-12-31T11:00:00Z"))
    print(f"[*] Zack D 3D pending/queued items: {len(pending)}")

    posted_today = any((p.get("dueAt") or "")[:10] == today_str and p.get("status") == "sent" for p in ig_posts)
    limit_hit = False

    for pid, item in pending:
        if limit_hit:
            break

        due_iso = item.get("due_at")
        if not due_iso:
            continue
        due_dt = datetime.fromisoformat(due_iso.replace("Z", "+00:00"))
        target_date = due_iso[:10]

        # Reconcile already-sent scheduled items
        if due_dt <= now_utc:
            if item.get("buffer_post_id") and item.get("facebook_post_id"):
                item["published"] = True
                item["published_at"] = due_iso
                continue
            if target_date == today_str and not posted_today and now_utc.hour >= SLOT_HOUR_UTC:
                # Slot time passed today and not yet posted -> post now as fallback
                due_iso = None
            else:
                # Bump missed past-due unqueued item forward to next open day (1/day strict)
                cand = max(latest_dt, now_utc.replace(hour=SLOT_HOUR_UTC, minute=0, second=0, microsecond=0)) + timedelta(days=1)
                while cand.strftime("%Y-%m-%d") in used_dates:
                    cand += timedelta(days=1)
                due_iso = cand.strftime("%Y-%m-%dT%H:%M:%SZ")
                item["due_at"] = due_iso
                used_dates.add(due_iso[:10])
                target_date = due_iso[:10]
                latest_dt = cand

        if not item.get("buffer_post_id"):
            ex = find_existing_post(ig_posts, item["title"], target_date)
            if ex:
                item["buffer_post_id"] = ex["id"]
        if not item.get("facebook_post_id"):
            ex = find_existing_post(fb_posts, item["title"], target_date)
            if ex:
                item["facebook_post_id"] = ex["id"]

        if item.get("buffer_post_id") and item.get("facebook_post_id"):
            item["queued_in_buffer"] = True
            if due_iso is None:
                item["published"] = True
                item["published_at"] = now_utc.isoformat()
            continue

        for svc, ch_id, field in [
            ("instagram", IG_CHANNEL_ID, "buffer_post_id"),
            ("facebook", FB_CHANNEL_ID, "facebook_post_id"),
        ]:
            if item.get(field):
                continue
            post_id, err = create_buffer_post(api_key, ch_id, svc, item["video_url"], item["caption"], due_iso)
            if post_id:
                print(f"[+] {pid} -> {svc} queued/published ({post_id}) for {due_iso or 'NOW'}")
                item[field] = post_id
                if due_iso is None:
                    posted_today = True
                time.sleep(2)
            else:
                print(f"[!] {pid} -> {svc} error: {err}")
                if "limit" in (err or "").lower() or "maximum" in (err or "").lower():
                    limit_hit = True
                    break

        if item.get("buffer_post_id") and item.get("facebook_post_id"):
            item["queued_in_buffer"] = True
            if due_iso is None:
                item["published"] = True
                item["published_at"] = now_utc.isoformat()

    with open(MANIFEST_FILE, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    print("[+] Done updating schedule_manifest.json.")


if __name__ == "__main__":
    main()
