#!/usr/bin/python3
"""Snapshot the TV schedule into guide.json and push when it changes."""

from __future__ import annotations

import bisect
import fcntl
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Jerusalem")
REPO = Path(__file__).resolve().parent
GUIDE_PATH = REPO / "guide.json"
LOCK_PATH = Path.home() / ".cache/tvprog-guide/snapshot.lock"
CHANNEL_MIN = 100
CHANNEL_MAX = 198
EXCLUDED = {199, 900}
WINDOW_HOURS = 48
TIMEOUT = 30
# Channels numbered below this (on-demand request channels) keep the original
# Tunarr guide/lineup path; everything from here up is built from the channel's
# full lineup so the window can reach WINDOW_HOURS ahead.
FULL_LINEUP_MIN = 120
# Mirrors Tunarr's TvGuideService constants.
GUIDE_MAX_PADDING_MS = 30 * 60 * 1000
GUIDE_MAX_FLEX_MS = 6 * 60 * 60 * 1000
DEFAULT_GUIDE_MIN_MS = 30 * 1000


def die(msg: str, code: int = 1) -> None:
    print(msg, file=sys.stderr)
    raise SystemExit(code)


def tunarr_base() -> str:
    url = os.environ.get("TUNARR_URL", "").strip().rstrip("/")
    if not url:
        die("TUNARR_URL is not set")
    return url


def get_json(base: str, path: str):
    try:
        with urllib.request.urlopen(base + path, timeout=TIMEOUT) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        die(f"request failed ({exc.code}) for {path}")
    except Exception as exc:
        die(f"request failed for {path}: {type(exc).__name__}")


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def iso_local(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=TZ).isoformat(timespec="seconds")


def acquire_lock():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = open(LOCK_PATH, "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        die("another snapshot is already running", 0)
    return handle


def included(number) -> bool:
    try:
        value = int(number)
    except (TypeError, ValueError):
        return False
    if value in EXCLUDED:
        return False
    return CHANNEL_MIN <= value <= CHANNEL_MAX


def title_index(programs: list) -> dict:
    index = {}
    for item in programs:
        if item.get("type") != "content":
            continue
        program = item.get("program") if isinstance(item.get("program"), dict) else {}
        pid = item.get("id") or program.get("uuid") or program.get("id")
        if not pid:
            continue
        title = (program.get("title") or item.get("title") or "").strip() or "Untitled"
        kind = program.get("type") if program.get("type") in {"episode", "movie"} else "content"
        rec = {"title": title, "kind": kind}
        show = None
        if isinstance(program.get("show"), dict):
            show = (program["show"].get("title") or "").strip()
        if show and show.lower() != title.lower():
            rec["show"] = show
        year = program.get("year")
        if isinstance(year, int) and year > 0:
            rec["year"] = year
        index[pid] = rec
    return index


def from_guide_item(item: dict, titles: dict) -> dict | None:
    lineup = item.get("lineupItem") if isinstance(item.get("lineupItem"), dict) else {}
    start = item.get("startTimeMs")
    duration = lineup.get("durationMs")
    if not isinstance(start, (int, float)) or not isinstance(duration, (int, float)):
        return None
    start_ms = int(start)
    end_ms = int(start + duration)
    typ = lineup.get("type")
    if typ in {"offline", "flex"}:
        return {
            "title": "Off air",
            "kind": "off",
            "start_ms": start_ms,
            "end_ms": end_ms,
            "start": iso_local(start_ms),
            "end": iso_local(end_ms),
        }
    meta = titles.get(lineup.get("id")) or {}
    rec = {
        "title": meta.get("title") or "Untitled",
        "kind": meta.get("kind") or "content",
        "start_ms": start_ms,
        "end_ms": end_ms,
        "start": iso_local(start_ms),
        "end": iso_local(end_ms),
    }
    if meta.get("show"):
        rec["show"] = meta["show"]
    if meta.get("year"):
        rec["year"] = meta["year"]
    return rec


def overlaps(program: dict, start_ms: int, end_ms: int) -> bool:
    return program["end_ms"] > start_ms and program["start_ms"] < end_ms


class Unsupported(Exception):
    """A channel/lineup shape the full-lineup builder does not model."""


def _dur(item: dict) -> float:
    value = item.get("durationMs", item.get("duration"))
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise Unsupported("item without a duration")
    return value


def norm_lineup_item(item: dict) -> dict:
    """Map a /programming lineup item to the guide's view of it."""
    typ = item.get("type")
    dur = _dur(item)
    if typ == "flex":
        return {"kind": "offline", "dur": dur}
    if typ == "filler" or (typ == "content" and item.get("fillerListId")):
        return {"kind": "filler", "dur": dur, "ftype": item.get("fillerType")}
    if typ in ("custom", "content"):
        return {
            "kind": "content",
            "dur": dur,
            "id": item.get("id"),
            "offset": item.get("startOffsetMs") or 0,
        }
    raise Unsupported(f"lineup item type {typ!r}")


def _in_midroll_group(it: dict) -> bool:
    if it["kind"] == "filler":
        return it.get("ftype") == "mid"
    return it["kind"] == "content" and it["offset"] > 0


def _is_anchor(it: dict) -> bool:
    return it["kind"] == "content" and it["offset"] == 0


def midroll_anchor(items: list, index: int) -> int:
    if not _in_midroll_group(items[index]):
        return index
    for i in range(index - 1, -1, -1):
        if _is_anchor(items[i]):
            return i
        if not _in_midroll_group(items[i]):
            break
    return index


def program_start_index(items: list, index: int) -> int:
    """First lineup item of the program that item `index` belongs to.

    Tunarr's own guide is built from the start of the hour, so the program on
    air at the start of a guide always begins at its real start. Walk back over
    mid-roll fillers, flex breaks and later segments to that program's first
    segment so the first row is not a fragment of it. Falls back to `index`.
    """
    first = midroll_anchor(items, index)
    cur = items[first]
    cur_id = cur.get("id") if cur["kind"] == "content" else None
    if cur["kind"] == "content" and cur["offset"] == 0:
        return first
    back_ms = 0.0
    k = first - 1
    while k >= 0 and back_ms <= 12 * 3600 * 1000:
        x = items[k]
        back_ms += x["dur"]
        if x["kind"] == "content":
            if cur_id is not None and x.get("id") != cur_id:
                break
            if x["offset"] == 0:
                return k
            cur_id = x.get("id")
        k -= 1
    return first


def build_guide_items(
    items: list, offsets: list, cycle_ms: float, anchor_ms: float,
    now_ms: int, end_ms: int, gmin_ms: float,
) -> list:
    """Port of Tunarr's TvGuideService.getChannelPrograms over the full lineup.

    Real clock time of an item is anchor + offset, repeating every cycle_ms.
    Filler and flex fold into the preceding program (up to 30 min), longer
    gaps stay as off-air entries; consecutive segments of one program merge.
    """
    n = len(items)
    if n == 0 or cycle_ms <= 0:
        raise Unsupported("empty lineup")
    if abs(sum(it["dur"] for it in items) - cycle_ms) > 5:
        raise Unsupported("lineup length differs from channel duration")

    def is_off(p: dict) -> bool:
        return p["type"] == "offline" or p["dur"] <= gmin_ms

    programs: list = []
    state = {"melded": 0}

    def push(start: float, it: dict) -> None:
        if it["kind"] == "content":
            cur = {"start": start, "type": "content", "dur": it["dur"], "id": it["id"]}
        else:
            cur = {"start": start, "type": "offline", "dur": it["dur"]}
        prev = programs[-1] if programs else None
        if prev is not None and is_off(cur) and (
            cur["dur"] <= GUIDE_MAX_PADDING_MS or is_off(prev)
        ):
            merged = dict(prev)
            merged["dur"] = prev["dur"] + cur["dur"]
            state["melded"] += cur["dur"]
            if state["melded"] > GUIDE_MAX_PADDING_MS and not is_off(prev):
                merged["dur"] -= state["melded"]
                programs[-1] = merged
                if merged["start"] + merged["dur"] < end_ms:
                    programs.append({
                        "start": merged["start"] + merged["dur"],
                        "type": "offline",
                        "dur": state["melded"],
                    })
                state["melded"] = 0
            else:
                programs[-1] = merged
        elif is_off(cur):
            state["melded"] = 0
            programs.append({"start": start, "type": "offline", "dur": cur["dur"]})
        else:
            state["melded"] = 0
            if prev is not None and prev["type"] == "content" and prev.get("id") == cur["id"]:
                merged = dict(prev)
                merged["dur"] = prev["dur"] + cur["dur"]
                programs[-1] = merged
            else:
                programs.append(cur)

    # Where is the channel at now_ms?
    if now_ms < anchor_ms:
        push(now_ms, {"kind": "offline", "dur": anchor_ms - now_ms})
        t, idx = anchor_ms, 0
    else:
        progress = (now_ms - anchor_ms) % cycle_ms
        cycle_start = now_ms - progress
        idx = min(max(bisect.bisect_right(offsets, progress) - 1, 0), n - 1)
        if idx + 1 < n and offsets[idx + 1] - progress < 1:
            idx += 1
        idx = program_start_index(items, idx)
        t = min(cycle_start + offsets[idx], now_ms)

    guard = 0
    while t < end_ms:
        it = items[idx]
        if it["dur"] > 0:
            push(t, it)
        t += it["dur"]
        idx = (idx + 1) % n
        guard += 1
        if guard > 20 * n + 100000:
            raise Unsupported("runaway lineup walk")

    out = []
    for p in programs:
        if is_off(p):
            start, dur = p["start"], p["dur"]
            if start <= now_ms:
                new_start = now_ms - (now_ms % (5 * 60 * 1000))
                if start < new_start:
                    dur -= new_start - start
                    start = new_start
            while start < end_ms and dur > 0:
                d = min(dur, GUIDE_MAX_FLEX_MS)
                if dur - GUIDE_MAX_FLEX_MS <= GUIDE_MAX_PADDING_MS:
                    d = dur
                out.append({"start": start, "type": "offline", "dur": d})
                dur -= d
                start += d
        else:
            out.append(p)
    return out


def program_meta(entry: dict) -> dict:
    program = entry.get("program") if isinstance(entry.get("program"), dict) else {}
    title = (program.get("title") or entry.get("title") or "").strip() or "Untitled"
    kind = program.get("type") if program.get("type") in {"episode", "movie"} else "content"
    rec = {"title": title, "kind": kind}
    show = None
    if isinstance(program.get("show"), dict):
        show = (program["show"].get("title") or "").strip()
    if show and show.lower() != title.lower():
        rec["show"] = show
    year = program.get("year")
    if isinstance(year, int) and year > 0:
        rec["year"] = year
    return rec


def full_lineup_programs(base: str, channel: dict, start_ms: int, end_ms: int) -> list:
    """Guide rows for one channel from /api/channels/{id}/programming."""
    if (channel.get("onDemand") or {}).get("enabled"):
        raise Unsupported("on-demand channel")
    data = get_json(base, f"/api/channels/{channel['id']}/programming")
    if not isinstance(data, dict):
        raise Unsupported("programming response was not an object")
    raw = data.get("lineup")
    if not isinstance(raw, list):
        raise Unsupported("programming response has no lineup")
    items = [norm_lineup_item(it) for it in raw]
    offsets = data.get("startTimeOffsets")
    if not (isinstance(offsets, list) and len(offsets) == len(items)):
        offsets, acc = [], 0
        for it in items:
            offsets.append(acc)
            acc += it["dur"]
    anchor = channel.get("startTime")
    if not isinstance(anchor, (int, float)):
        raise Unsupported("channel has no startTime")
    cycle = channel.get("duration")
    if not isinstance(cycle, (int, float)) or cycle <= 0:
        cycle = sum(it["dur"] for it in items)
    gmin = channel.get("guideMinimumDuration")
    gmin_ms = gmin if isinstance(gmin, (int, float)) else DEFAULT_GUIDE_MIN_MS
    # guideMinimumDuration is stored in seconds on the channel; Tunarr compares
    # it to item durations in ms, so a 30000 value means 30 s either way.
    metas = {
        pid: program_meta(entry)
        for pid, entry in (data.get("programs") or {}).items()
        if isinstance(entry, dict)
    }
    rows = []
    for gi in build_guide_items(items, offsets, cycle, anchor, start_ms, end_ms, gmin_ms):
        s = int(gi["start"])
        e = int(gi["start"] + gi["dur"])
        if gi["type"] == "offline":
            rec = {"title": "Off air", "kind": "off"}
        else:
            meta = metas.get(gi["id"]) or {}
            rec = {"title": meta.get("title") or "Untitled", "kind": meta.get("kind") or "content"}
        rec.update({"start_ms": s, "end_ms": e, "start": iso_local(s), "end": iso_local(e)})
        if gi["type"] != "offline":
            if meta.get("show"):
                rec["show"] = meta["show"]
            if meta.get("year"):
                rec["year"] = meta["year"]
        rows.append(rec)
    return rows


def legacy_programs(base, channel_id, guide_q, lineup_q, start_ms, end_ms):
    guide = get_json(base, f"/api/guide/channels/{channel_id}?{guide_q}")
    lineup = get_json(base, f"/api/channels/{channel_id}/lineup?{lineup_q}")
    if not isinstance(guide, list):
        die(f"guide for {channel_id} was not a list")
    programs = lineup.get("programs") if isinstance(lineup, dict) else []
    titles = title_index(programs if isinstance(programs, list) else [])
    items = []
    for entry in guide:
        rec = from_guide_item(entry, titles)
        if rec and overlaps(rec, start_ms, end_ms):
            items.append(rec)
    items.sort(key=lambda item: (item["start_ms"], item["end_ms"]))
    return items


def schedule_payload(data: dict) -> dict:
    # Compare only the lineup. The requested window slides with "now",
    # so including it would push a new commit every run.
    return {"timezone": data.get("timezone"), "channels": data.get("channels")}


def git(*args, check=True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=REPO,
        check=check,
        text=True,
        capture_output=True,
    )


def maybe_push(payload: dict) -> str:
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    previous = None
    if GUIDE_PATH.exists():
        try:
            previous = json.loads(GUIDE_PATH.read_text())
        except json.JSONDecodeError:
            previous = None
    changed = previous is None or schedule_payload(previous) != schedule_payload(payload)
    if not changed:
        print("guide unchanged, not pushing")
        return "unchanged"
    GUIDE_PATH.write_text(text)
    if os.environ.get("SNAPSHOT_PUSH", "1") not in {"1", "true", "yes"}:
        print("wrote guide.json (push disabled)")
        return "written"
    git("add", "guide.json")
    staged = git("diff", "--cached", "--quiet", check=False)
    if staged.returncode == 0:
        print("guide.json already committed")
        return "unchanged"
    commit = git("-c", "commit.gpgsign=false", "commit", "-m", "Update guide snapshot", check=False)
    if commit.returncode != 0:
        die((commit.stderr or commit.stdout or "git commit failed").strip())
    pushed = git("push", "origin", "HEAD", check=False)
    if pushed.returncode != 0:
        die((pushed.stderr or pushed.stdout or "git push failed").strip())
    print("pushed guide snapshot")
    return "pushed"


def main() -> None:
    out_path = os.environ.get("SNAPSHOT_OUT", "").strip()
    lock = None if out_path else acquire_lock()
    base = tunarr_base()
    now = datetime.now(TZ)
    start = now
    end = now + timedelta(hours=WINDOW_HOURS)
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    guide_q = (
        f"dateFrom={urllib.parse.quote(iso_utc(start))}"
        f"&dateTo={urllib.parse.quote(iso_utc(end))}"
    )
    lineup_q = (
        f"from={urllib.parse.quote(iso_utc(start))}"
        f"&to={urllib.parse.quote(iso_utc(end))}"
    )

    channels = get_json(base, "/api/channels")
    if not isinstance(channels, list):
        die("channels response was not a list")

    out = []
    for channel in sorted(
        (item for item in channels if isinstance(item, dict)),
        key=lambda item: int(item.get("number") or 0),
    ):
        number = channel.get("number")
        if not included(number):
            continue
        channel_id = channel.get("id")
        name = channel.get("name") or f"Channel {number}"
        if not channel_id:
            print(f"skipping {number}: no id", file=sys.stderr)
            continue
        items = None
        if int(number) >= FULL_LINEUP_MIN:
            try:
                rows = full_lineup_programs(base, channel, start_ms, end_ms)
                items = [r for r in rows if overlaps(r, start_ms, end_ms)]
                items.sort(key=lambda item: (item["start_ms"], item["end_ms"]))
            except (Unsupported, KeyError, TypeError, ValueError) as exc:
                print(f"channel {number}: full lineup unavailable ({exc}); using 12h guide", file=sys.stderr)
                items = None
        if items is None:
            items = legacy_programs(base, channel_id, guide_q, lineup_q, start_ms, end_ms)
        out.append({"number": int(number), "name": name, "programs": items})

    if not out:
        die("no channels in range 100-198")

    generated = datetime.now(TZ)
    payload = {
        "generated_at": generated.isoformat(timespec="seconds"),
        "generated_at_ms": int(generated.timestamp() * 1000),
        "timezone": "Asia/Jerusalem",
        "window": {
            "start_ms": start_ms,
            "end_ms": end_ms,
            "start": iso_local(start_ms),
            "end": iso_local(end_ms),
        },
        "channels": out,
    }
    if out_path:
        Path(out_path).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        print(f"wrote {out_path} (no git)")
        return
    status = maybe_push(payload)
    total = sum(len(channel["programs"]) for channel in out)
    print(
        f"{status}: {len(out)} channels, {total} programs, "
        f"generated {payload['generated_at']}"
    )


if __name__ == "__main__":
    main()
