import argparse
import json
import os
import re
import secrets
import socket
import subprocess
import time
from datetime import date, datetime, time as clock, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent
POSTS = BASE / "posts.json"
STATE = BASE / "bale-services-state.json"
TEHRAN = ZoneInfo("Asia/Tehran")
POST_TIMES = ("07:05", "08:05", "09:05")
POST_KINDS = ("photo", "text", "text")
DAYS = 60
SLOTS_PER_DAY = len(POST_TIMES)
WINDOW_START, WINDOW_END = clock(7), clock(22)
# Leave 30 seconds before closing; urlopen uses a 25-second timeout.
SEND_RESERVE = timedelta(seconds=30)
CHAT = re.compile(r"@[a-zA-Z0-9_]+|-?[1-9][0-9]{0,15}")
TOKEN = re.compile(r"\d+:[A-Za-z0-9_-]+")


class BaleRejected(RuntimeError):
    pass


class UncertainDelivery(RuntimeError):
    pass


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def validate_posts():
    posts = read_json(POSTS)
    expected_count = DAYS * SLOTS_PER_DAY
    if not isinstance(posts, list) or len(posts) != expected_count:
        raise ValueError(f"posts.json must contain exactly {expected_count} posts.")
    messages = set()
    for index, post in enumerate(posts):
        zero_day, zero_slot = divmod(index, SLOTS_PER_DAY)
        day, slot = zero_day + 1, zero_slot + 1
        kind = POST_KINDS[zero_slot]
        expected = (f"onesms-services-d{day:02}-s{slot}", day, slot, kind, POST_TIMES[zero_slot])
        if (post["id"], post["day"], post["slot"], post["kind"], post["time"]) != expected:
            raise ValueError(f"Invalid post order, type or hour at day {day} slot {slot}.")
        body = post["text"]
        limit = 1024 if kind == "photo" else 4096
        if not 1 <= len(body.encode("utf-16-le")) // 2 <= limit or body in messages:
            raise ValueError(f"Empty, duplicate or oversized text at day {day} slot {slot}.")
        messages.add(body)
        if kind == "photo":
            name = post["media"]
            asset = BASE / name
            if name != f"onesms-day-{day:02}.png" or not asset.is_file() or not 8 < asset.stat().st_size <= 10_000_000:
                raise ValueError(f"Missing or invalid photo for day {day}.")
    return posts


def repository_state():
    if STATE.exists():
        return read_json(STATE)
    return {"channel": None, "start_date": None, "sent": {}, "pending": None}


def save_state(state):
    updated = STATE.with_suffix(".tmp")
    updated.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    updated.replace(STATE)
    for args in (["git", "add", "--", STATE.name],
                 ["git", "commit", "-m", "Update OneSMS Bale services publication state"],
                 ["git", "push", "origin", "HEAD"]):
        result = subprocess.run(args, cwd=BASE, capture_output=True)
        if result.returncode:
            raise RuntimeError(f"State sync failed ({args[1]}). Check workflow write access and branch rules.")


def bale(method, token, fields, photo=None):
    if photo:
        boundary = secrets.token_hex(24)
        parts = []
        for key, value in fields.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; '
                      f'filename="{photo.name}"\r\nContent-Type: image/png\r\n\r\n').encode())
        parts += [photo.read_bytes(), f"\r\n--{boundary}--\r\n".encode()]
        body = b"".join(parts)
        content_type = f"multipart/form-data; boundary={boundary}"
    else:
        body = json.dumps(fields, ensure_ascii=False).encode()
        content_type = "application/json"
    request = Request(f"https://tapi.bale.ai/bot{token}/{method}", data=body,
                      headers={"Content-Type": content_type}, method="POST")
    try:
        with urlopen(request, timeout=25) as result:
            response = json.load(result)
    except HTTPError as error:
        if 400 <= error.code < 500:
            raise BaleRejected(f"Bale rejected {method} with HTTP {error.code}.") from None
        raise UncertainDelivery(f"Bale returned HTTP {error.code} for {method}.") from None
    except URLError as error:
        if isinstance(error.reason, (socket.gaierror, ConnectionRefusedError)):
            raise BaleRejected(f"Connection to Bale could not start for {method}; the next run will retry.") from None
        raise UncertainDelivery(f"No reliable Bale response for {method}.") from None
    except (OSError, ValueError):
        raise UncertainDelivery(f"No reliable Bale response for {method}.") from None
    if isinstance(response, dict) and response.get("ok") is False:
        detail = str(response.get("description", "")).replace(token, "[REDACTED]").splitlines()
        raise BaleRejected(f"Bale rejected {method}. {detail[0][:200] if detail else ''}")
    if not isinstance(response, dict) or response.get("ok") is not True or not isinstance(response.get("result"), dict):
        raise UncertainDelivery(f"Unexpected answer for {method}.")
    return response["result"]


def send(post, channel, token):
    fields = {"chat_id": channel}
    if post["kind"] == "photo":
        fields["caption"] = post["text"]
        result = bale("sendPhoto", token, fields, BASE / post["media"])
    else:
        fields["text"] = post["text"]
        result = bale("sendMessage", token, fields)
    message_id = result.get("message_id")
    if type(message_id) is not int or message_id <= 0:
        raise UncertainDelivery("Bale did not return a usable message ID.")
    return message_id


def get_channel(name, required=True):
    channel = os.environ.get(name, "").strip().lower()
    if not channel and not required:
        return None
    if not CHAT.fullmatch(channel):
        raise ValueError(f"Set {name} to @channel_username or the channel's numeric Bale ID.")
    return channel if channel.startswith("@") else int(channel)


def get_token():
    value = os.environ.get("BALE_BOT_TOKEN", "").strip()
    if not TOKEN.fullmatch(value):
        raise ValueError("Set BALE_BOT_TOKEN in Actions secrets.")
    return value


def render(posts, day, slot):
    return [post for post in posts if post["day"] == day and (slot == 0 or slot == post["slot"])]


def show_preview(posts):
    for post in posts:
        print(f"{post['time']} | {post['category']} | {post['id']}")
        if post["kind"] == "photo":
            print(f"Image: {post['media']}")
        print(post["text"])
        print()


def channel_id(target, token):
    chat = bale("getChat", token, {"chat_id": target})
    if chat.get("type") != "channel" or type(chat.get("id")) is not int or not chat["id"]:
        raise ValueError("The destination must be a Bale channel.")
    return chat["id"]


def check_channels():
    token = get_token()
    bot = bale("getMe", token, {})
    print("Bale connected. Bot identity verified." if bot.get("is_bot") else "Bale responded to getMe.")
    configured = {}
    for name in ("BALE_CHANNEL_ID", "BALE_TEST_CHANNEL_ID"):
        target = get_channel(name, required=False)
        if target is not None:
            configured[name] = channel_id(target, token)
            print(f"{name}: channel found.")
    if len(configured) == 2 and len(set(configured.values())) != 2:
        raise ValueError("Production and test must be different Bale channels.")


def test_day(posts):
    token = get_token()
    test_channel = channel_id(get_channel("BALE_TEST_CHANNEL_ID"), token)
    live_target = get_channel("BALE_CHANNEL_ID", required=False)
    if live_target is not None and test_channel == channel_id(live_target, token):
        raise ValueError("Set a test channel different from the production channel.")
    if repository_state()["channel"] == test_channel:
        raise ValueError("The test channel is the recorded production channel.")
    for index, post in enumerate(posts):
        if index:
            time.sleep(3)
        print(f"{post['id']} sent to test. Message ID {send(post, test_channel, token)}")


def test_main(posts, day, slot):
    if slot == 0:
        raise ValueError("Select slot 1, 2 or 3 for a single test on the production channel.")
    post, = render(posts, day, slot)
    token = get_token()
    channel = channel_id(get_channel("BALE_CHANNEL_ID"), token)
    annotated = {**post, "text": "🧪 تست انتشار\n\n" + post["text"]}
    message_id = send(annotated, channel, token)
    print(f"{post['id']} sent as a test to the production channel. Bale message ID {message_id}.")


def due_posts(posts, state, now, start):
    if not start:
        return []
    start = date.fromisoformat(start)
    return [post for post in posts if post["id"] not in state["sent"]
            and datetime.combine(start + timedelta(days=post["day"] - 1),
                                 clock.fromisoformat(post["time"]), TEHRAN) <= now]


def show_status(posts, state, now):
    start = state["start_date"] or os.environ.get("BALE_SERVICE_CAMPAIGN_START_DATE", "").strip()
    due = due_posts(posts, state, now, start)
    today = [receipt for receipt in state["sent"].values()
             if datetime.fromisoformat(receipt["at"]).astimezone(TEHRAN).date() == now.date()]
    print(f"Start date: {start or 'unset'} | Sent: {len(state['sent'])}/{len(posts)} | Due: {len(due)} | Sent today: {len(today)}")
    if state["pending"]:
        print(f"Delivery needs review: {state['pending']['id']}")
    if due:
        print(f"Oldest due post: {due[0]['id']}")
    for receipt in today:
        print(f"{receipt['at']} | {receipt['id']} | Bale message ID {receipt['message_id']}")


def posting_enabled():
    return os.environ.get("ENABLE_BALE_POSTING", "").strip().lower() == "true"


def audit_publication(posts, state, now):
    if not posting_enabled():
        print("Publication audit skipped: automatic posting is paused.")
        return
    start = state["start_date"] or os.environ.get("BALE_SERVICE_CAMPAIGN_START_DATE", "").strip()
    if not start:
        raise ValueError("Set BALE_SERVICE_CAMPAIGN_START_DATE (YYYY-MM-DD, Tehran local date) in Actions variables.")
    cutoff = datetime.combine(now.date(), WINDOW_END, TEHRAN)
    if now < cutoff:
        print(f"Publication audit will be available after {cutoff:%H:%M} Tehran.")
        return
    confirmed = {
        post_id: receipt for post_id, receipt in state["sent"].items()
        if datetime.fromisoformat(receipt["at"]).astimezone(TEHRAN) <= cutoff
    }
    overdue = due_posts(posts, {"sent": confirmed}, cutoff, start)
    if overdue:
        examples = ", ".join(post["id"] for post in overdue[:6])
        detail = f" Pending verification: {state['pending']['id']}." if state["pending"] else ""
        raise RuntimeError(
            f"{len(overdue)} scheduled post(s) lacked publication confirmation by {cutoff:%H:%M} "
            f"on {cutoff:%Y-%m-%d} Tehran. Oldest: {examples}.{detail}"
        )
    print(f"All posts due by {cutoff:%H:%M} on {cutoff:%Y-%m-%d} Tehran were confirmed.")


def publish_next(posts, state, now):
    if not posting_enabled():
        print("Automatic posting is disabled. Set the Actions variable ENABLE_BALE_POSTING to true when ready.")
        return
    if not in_scheduled_window(now, now.date()):
        print(f"Outside the {WINDOW_START:%H:%M}–{WINDOW_END:%H:%M} Tehran sending window. Scheduled posts stay in the queue.")
        return
    if state["pending"]:
        raise RuntimeError(f"Inspect Bale before retrying pending post {state['pending']['id']}.")
    start = state["start_date"] or os.environ.get("BALE_SERVICE_CAMPAIGN_START_DATE", "").strip()
    if not start:
        raise ValueError("Set BALE_SERVICE_CAMPAIGN_START_DATE (YYYY-MM-DD, Tehran local date) in Actions variables.")
    if len(state["sent"]) == len(posts):
        print(f"All {len(posts)} posts have been sent.")
        return
    recent = sorted(datetime.fromisoformat(entry["at"]).astimezone(TEHRAN) for entry in state["sent"].values())
    if len([stamp for stamp in recent if stamp.date() == now.date()]) >= SLOTS_PER_DAY:
        print("Daily cap reached. Unsent posts remain queued.")
        return
    if recent and now - recent[-1] < timedelta(minutes=20):
        print("Minimum spacing between posts has not elapsed.")
        return
    due = due_posts(posts, state, now, start)
    if not due:
        print("No post due yet.")
        return
    publish_post(due[0], state, publication_day=now.date(), start=start)


def publish_now(posts, state, day, slot):
    if slot == 0:
        raise ValueError("Select slot 1, 2 or 3 for manual publication.")
    post, = render(posts, day, slot)
    if receipt := state["sent"].get(post["id"]):
        raise ValueError(f"{post['id']} was already published. Bale message ID {receipt['message_id']}.")
    if state["pending"]:
        raise RuntimeError(f"Inspect Bale before retrying pending post {state['pending']['id']}.")
    publish_post(post, state)


def in_scheduled_window(now, publication_day):
    cutoff = datetime.combine(publication_day, WINDOW_END, TEHRAN)
    return (
        now.date() == publication_day
        and WINDOW_START <= now.time()
        and now < cutoff - SEND_RESERVE
    )


def publish_post(post, state, *, publication_day=None, start=None):
    token = get_token()
    channel = channel_id(get_channel("BALE_CHANNEL_ID"), token)
    if state["channel"] and state["channel"] != channel:
        raise ValueError("Production channel differs from the saved Bale channel.")
    now = datetime.now(TEHRAN)
    if publication_day is not None and not in_scheduled_window(now, publication_day):
        print("Posting window just closed. The post remains queued.")
        return
    if start is not None:
        state["start_date"] = start
    state.update(channel=channel, pending={"id": post["id"], "at": now.isoformat()})
    save_state(state)
    if publication_day is not None and not in_scheduled_window(datetime.now(TEHRAN), publication_day):
        state["pending"] = None
        save_state(state)
        print("Posting window closed while recording state. The post remains queued.")
        return
    try:
        message_id = send(post, channel, token)
    except BaleRejected:
        state["pending"] = None
        save_state(state)
        raise
    state["sent"][post["id"]] = {**state["pending"], "message_id": message_id}
    state["pending"] = None
    save_state(state)
    print(f"{post['id']} published. Bale message ID {message_id}.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--mode",
        choices=["validate", "preview", "check", "test", "test_main", "publish", "publish_now", "status", "audit"],
        default="preview",
    )
    parser.add_argument("--day", type=int, choices=range(1, DAYS + 1), default=1, metavar="1..60")
    parser.add_argument("--slot", type=int, choices=range(SLOTS_PER_DAY + 1), default=0, metavar="0..3")
    args = parser.parse_args()
    try:
        posts = validate_posts()
        if args.mode == "validate":
            print(f"{len(posts)} posts and {DAYS} photo files validated.")
        elif args.mode == "preview":
            show_preview(render(posts, args.day, args.slot))
        elif args.mode == "check":
            check_channels()
        elif args.mode == "test":
            test_day(render(posts, args.day, args.slot))
        elif args.mode == "test_main":
            test_main(posts, args.day, args.slot)
        elif args.mode == "publish_now":
            publish_now(posts, repository_state(), args.day, args.slot)
        elif args.mode == "status":
            show_status(posts, repository_state(), datetime.now(TEHRAN))
        elif args.mode == "audit":
            audit_publication(posts, repository_state(), datetime.now(TEHRAN))
        else:
            publish_next(posts, repository_state(), datetime.now(TEHRAN))
    except (RuntimeError, ValueError, OSError, KeyError, TypeError) as error:
        parser.exit(1, f"OneSMS Bale: {error}\n")


if __name__ == "__main__":
    main()
