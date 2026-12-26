"""
Shrink call recordings to a very small size (Opus speech audio, mono).

- Originals are NEVER changed or deleted. Small copies go to the folder you choose.
- File names, subfolders and dates are kept.
- You can stop any time (Ctrl+C) and run it again: finished files are skipped.
- Every setting has a default. Press Enter to accept it.

- Recordings that were cut off ("moov" missing) can be repaired if untrunc is found:
  https://github.com/anthwlock/untrunc/releases - extract it next to this script.

Needs: Python 3.8+ and ffmpeg (untrunc is optional)
Run:   python shrink_calls.py
"""
import calendar
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

QUALITY = {"1": 8, "2": 12, "3": 16, "4": 24}  # kbps
QUALITY_HELP = "1 = smallest, 2 = small and clear, 3 = better, 4 = high, or your own kbps from 6 to 64"
AUDIO = {".m4a", ".mp3", ".amr", ".3ga", ".3gp", ".aac", ".wav", ".ogg", ".opus", ".mp4", ".awb", ".flac"}
TEST_COUNT = 5
MIN_FREE = 200 * 1024 * 1024  # stop before the destination drive is completely full
SAVED = Path.home() / ".shrink_calls.json"
CORES = os.cpu_count() or 4
DEFAULTS = {"quality": "2", "split": [], "from": "", "to": "", "hours": "", "name": "", "exclude": "",
            "size": "", "length": "", "types": "", "volume": False, "redo": False, "workers": CORES,
            "repair": True}


# ---------- small helpers ----------

def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def run(cmd, **options):
    return subprocess.run(cmd, **options, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")


def duration(path):
    r = run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
             "format=duration", "-of", "default=nw=1:nk=1", str(path)])
    try:
        return float(r.stdout.strip())
    except ValueError:
        return None


def inside(path, folder):
    return path == folder or folder in path.parents


# ---------- reading what the user types ----------

def kbps(text):
    text = text.strip().lower()
    if text in QUALITY:
        return QUALITY[text]
    n = int(re.sub(r"\s*k(bps)?$", "", text))
    if not 6 <= n <= 64:
        raise ValueError
    return n


def parse_date(text, end=False):
    """2024 / 2024-06 / 2024-06-15 / 15-06-2024, optional ' 14:30', or 90d (90 days ago).
    With end=True, gives the last moment of that year, month, day or minute."""
    text = text.strip().lower().replace("/", "-")
    m = re.fullmatch(r"(\d+)d", text)
    if m:
        return datetime.now() - timedelta(days=int(m[1]))
    day, _, clock = text.partition(" ")
    if re.fullmatch(r"\d{4}", day):
        y, mo, d = int(day), 12 if end else 1, 31 if end else 1
    elif re.fullmatch(r"\d{4}-\d{1,2}", day):
        y, mo = map(int, day.split("-"))
        d = calendar.monthrange(y, mo)[1] if end and 1 <= mo <= 12 else 1
    elif re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", day):
        y, mo, d = map(int, day.split("-"))
    elif re.fullmatch(r"\d{1,2}-\d{1,2}-\d{4}", day):
        d, mo, y = map(int, day.split("-"))
    else:
        raise ValueError
    if clock.strip():
        h, mi = map(int, clock.strip().split(":"))
    else:
        h, mi = (23, 59) if end else (0, 0)
    return datetime(y, mo, d, h, mi, 59 if end else 0, 999999 if end else 0)


def parse_range(text):
    """'2-10', '2-' (2 or more), '-10' (up to 10)."""
    lo, sep, hi = text.replace(" ", "").partition("-")
    if not sep or not (lo or hi):
        raise ValueError
    lo, hi = float(lo or 0), float(hi or "inf")
    if lo > hi:
        raise ValueError
    return lo, hi


def parse_hours(text):
    def minutes(t):
        t = datetime.strptime(t, "%H:%M")
        return t.hour * 60 + t.minute
    a, b = text.replace(" ", "").split("-")
    return minutes(a), minutes(b)


def words(text):
    return [w.strip().lower() for w in text.split(",") if w.strip()]


def types(text):
    found = {"." + w.lstrip(".") for w in words(text)}
    if not found <= AUDIO:
        raise ValueError
    return found


def ask(prompt, check, old=""):
    """Ask until the answer is valid. Enter returns `old`."""
    while True:
        text = input(prompt).strip()
        if not text:
            return old
        try:
            check(text)
            return text
        except (ValueError, OverflowError):
            print("  Sorry, I could not understand that. Please try again.")


def ask_filter(prompt, check, old):
    if old:
        prompt += f"\n  (now: {old}; type - to clear it)"
    text = ask(prompt + "\n  > ", lambda t: t == "-" or check(t), old)
    return "" if text == "-" else text


# ---------- finding and choosing recordings ----------

def call_date(path, modified):
    """Samsung puts the call time in the name: ..._240115_143022.m4a. Copying a file can
    change its own date, so the name is used first. Returns (date, came from name)."""
    for day, clock in reversed(re.findall(r"(?<!\d)(20\d{6}|\d{6})[_-](\d{6})(?!\d)", path.stem)):
        try:
            when = datetime.strptime(day[-6:] + clock, "%y%m%d%H%M%S")
        except ValueError:
            continue
        if when <= datetime.now() + timedelta(days=1):
            return when, True
    return datetime.fromtimestamp(modified), False


def scan(src, dst):
    """List every recording with its small copy, never giving two files the same output.
    Done before any filtering, so output names are the same whatever is selected."""
    files, used = [], set()
    tests = str(dst) + "_test_"
    for f in sorted(src.rglob("*")):
        if f.suffix.lower() not in AUDIO or f.name.startswith("._") or not f.is_file():
            continue
        if inside(f, dst) or str(f).startswith(tests):
            continue
        rel = f.relative_to(src).with_suffix(".ogg")
        if str(rel).lower() in used:
            rel = rel.with_name(f.name + ".ogg")
        used.add(str(rel).lower())
        st = f.stat()
        when, named = call_date(f, st.st_mtime)
        files.append({"src": f, "rel": rel, "size": st.st_size, "when": when, "named": named})
    return files


def select(files, s):
    start = parse_date(s["from"]) if s["from"] else datetime.min
    end = parse_date(s["to"], True) if s["to"] else datetime.max
    names, excluded = words(s["name"]), words(s["exclude"])
    kinds = types(s["types"]) if s["types"] else AUDIO
    lo, hi = parse_range(s["size"]) if s["size"] else (0, float("inf"))
    hours = parse_hours(s["hours"]) if s["hours"] else None
    out = []
    for f in files:
        rel = str(f["src"].name if f["src"].parent == s["src"] else f["src"].relative_to(s["src"])).lower()
        if not (start <= f["when"] <= end and f["src"].suffix.lower() in kinds):
            continue
        if not lo <= f["size"] / 1048576 <= hi:
            continue
        if (names and not any(w in rel for w in names)) or any(w in rel for w in excluded):
            continue
        if hours:
            now, (a, b) = f["when"].hour * 60 + f["when"].minute, hours
            if not (a <= now <= b if a <= b else now >= a or now <= b):  # 22:00-06:00 passes midnight
                continue
        out.append(f)
    if s["length"] and out:
        todo = [f for f in out if "secs" not in f]
        if todo:
            print(f"Checking the length of {len(todo)} calls...")
            with ThreadPoolExecutor(CORES) as pool:
                for f, secs in zip(todo, pool.map(lambda x: duration(x["src"]), todo)):
                    f["secs"] = secs
        lo, hi = parse_range(s["length"])
        # unreadable files stay in, so they end up in failed.txt instead of vanishing
        out = [f for f in out if f["secs"] is None or lo <= f["secs"] / 60 <= hi]
    return out


def quality_for(f, s):
    for upto, q in sorted(s["split"], key=lambda r: parse_date(r[0], True)):
        if f["when"] <= parse_date(upto, True):
            return kbps(q)
    return kbps(s["quality"])


def copies(f, dst):
    out = dst / f["rel"]
    # the second name is used when shrinking did not help and the original was copied
    return out, out.with_name(out.name + ".original" + f["src"].suffix)


def estimate(jobs, s):
    """Expected output size, from the real length of a few of the recordings."""
    size = secs = 0
    sample = random.sample(jobs, min(24, len(jobs)))
    with ThreadPoolExecutor(CORES) as pool:
        for f, d in zip(sample, pool.map(lambda x: duration(x["src"]), sample)):
            if d:
                size, secs = size + f["size"], secs + d
    if not size:
        return None
    return sum(min(f["size"], f["size"] * secs / size * quality_for(f, s) * 125) for f in jobs)


# ---------- converting ----------

def convert(f, dst, s, stop):
    """Returns (status, original size, new size, message)."""
    if stop.is_set():
        return "stopped", 0, 0, ""
    src, size = f["src"], f["size"]
    out, kept = copies(f, dst)
    if not s["redo"]:
        for done in (out, kept):
            if done.exists():
                return "skipped", size, done.stat().st_size, ""
    tmp = out.with_name(out.name + ".part")
    try:
        if shutil.disk_usage(dst).free < MIN_FREE:
            stop.set()
            return "full", 0, 0, ""
        out.parent.mkdir(parents=True, exist_ok=True)
        level = ["-af", "dynaudnorm"] if s["volume"] else []
        r = run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-map", "0:a:0", "-vn", "-ac", "1", *level,
                 "-c:a", "libopus", "-b:a", f"{quality_for(f, s)}k", "-application", "voip",
                 "-frame_duration", "60", "-threads", "1", "-f", "ogg", str(tmp)])
        if stop.is_set():
            return "stopped", 0, 0, ""
        if "moov atom not found" in r.stderr:
            return "damaged", size, 0, "cut off while recording or copying (moov missing)"
        if r.returncode != 0:
            lines = r.stderr.strip().splitlines()
            return "failed", size, 0, lines[-1] if lines else "ffmpeg error"
        a, b = duration(src), duration(tmp)
        if not b or (a and abs(a - b) > max(2, a * 0.02)):
            return "failed", size, 0, f"length mismatch (original {a}s, copy {b}s)"
        status, target, other = "ok", out, kept
        if tmp.stat().st_size >= size:
            shutil.copyfile(src, tmp)
            status, target, other = "copied", kept, out
        st = src.stat()
        os.utime(tmp, (st.st_atime, st.st_mtime))  # keep the original date
        os.replace(tmp, target)
        if other.exists():
            other.unlink()
        return status, size, target.stat().st_size, ""
    except OSError as e:
        return "failed", size, 0, str(e)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def find_untrunc():
    """On the PATH, next to this script, or in an untrunc... folder next to it."""
    name = "untrunc.exe" if os.name == "nt" else "untrunc"
    here = Path(__file__).resolve().parent
    for pattern in (name, f"untrunc*/{name}", f"untrunc*/*/{name}"):
        for found in here.glob(pattern):
            if found.is_file():
                return str(found)
    return shutil.which("untrunc")


def repair(f, files, dst, s, stop, tool):
    """Rebuild a cut-off recording using healthy ones as a guide, then convert it.
    Works on copies in a temporary folder. Returns (status, size, new size, message)."""
    src, size = f["src"], f["size"]
    if size < 10000:
        return "failed", size, 0, "damaged and almost empty, nothing to recover"
    work = dst / ".repair"
    ext = src.suffix.lower()
    same_type = [g for g in files if g is not f and g["src"].suffix.lower() == ext and g["size"] > 10000]
    same_type.sort(key=lambda g: abs(g["when"] - f["when"]))  # closest date: most likely same phone settings
    best, tried = None, 0
    try:
        for g in same_type[:20]:
            secs = duration(g["src"])
            if not secs:
                continue
            tried += 1
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir(parents=True)
            shutil.copyfile(g["src"], work / f"good{ext}")
            shutil.copyfile(src, work / f"broken{ext}")
            try:
                run([tool, "-n", f"good{ext}", f"broken{ext}"], cwd=str(work), timeout=600)
            except subprocess.TimeoutExpired:
                pass
            for fixed in work.glob("broken*_fixed*"):
                got = duration(fixed) or 0
                share = got / (size * secs / g["size"])  # compared with what the file size suggests
                if got >= 1 and (not best or got > best[0]):
                    keep = dst / f".repaired{ext}"
                    os.replace(fixed, keep)
                    best = got, share, keep
            if tried == 3 or (best and best[1] > 0.9):
                break
        if not best:
            return "failed", size, 0, "damaged, and the repair did not work" if tried else \
                f"damaged, and there is no healthy {ext} file to use as a guide"
        got, share, keep = best
        st = src.stat()
        os.utime(keep, (st.st_atime, st.st_mtime))
        status, _, new, msg = convert({**f, "src": keep}, dst, {**s, "redo": True}, stop)
        if status not in ("ok", "copied"):
            return "failed", size, 0, f"damaged, repaired copy could not be converted: {msg}"
        note = "" if share > 0.75 else " - probably only a part"
        return "repaired", size, new, f"{got / 60:.1f} min recovered{note}"
    except OSError as e:
        return "failed", size, 0, f"damaged, repair stopped: {e}"
    finally:
        shutil.rmtree(work, ignore_errors=True)
        try:
            (dst / f".repaired{ext}").unlink()
        except OSError:
            pass


def update_failed(dst, jobs, failures):
    """failed.txt keeps earlier failures until those files are tried again."""
    log = dst / "failed.txt"
    tried = {str(f["src"]) for f in jobs}
    old = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    lines = [x for x in old if x and x.split("\t")[0] not in tried] + failures
    if lines:
        log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    elif log.exists():
        log.unlink()
    return log


def convert_all(jobs, files, dst, s):
    dst.mkdir(parents=True, exist_ok=True)
    print(f"\nSaving to: {dst}\nPress Ctrl+C to stop; run again to continue.\n")
    stop = threading.Event()
    before = after = worked = 0
    total = sum(f["size"] for f in jobs)
    count, failures, damaged = Counter(), [], []
    tool = find_untrunc() if s["repair"] else None
    start = time.time()
    pool = ThreadPoolExecutor(max_workers=s["workers"])
    interrupted = False
    try:
        futures = {pool.submit(convert, f, dst, s, stop): f for f in jobs}
        for i, fut in enumerate(as_completed(futures), 1):
            status, a, b, msg = fut.result()
            count[status] += 1
            total -= a
            if status == "damaged":
                damaged.append((futures[fut], msg))
            elif status == "failed":
                failures.append(f"{futures[fut]['src']}\t{msg}")
            else:
                before, after = before + a, after + b
            if status != "skipped":
                worked += a
            left = f"about {(time.time() - start) / worked * total / 60:.0f} min left" if worked and time.time() - start > 10 else ""
            print(f"\r{i}/{len(jobs)}  {human(before)} -> {human(after)}  {left}      ", end="", flush=True)
        if damaged and tool and not count["full"]:
            print(f"\n\nTrying to repair {len(damaged)} damaged recordings...")
        for f, msg in damaged:
            if tool and not count["full"]:
                status, a, b, msg = repair(f, files, dst, s, stop, tool)
                print(f"  {f['src'].name}: {msg}")
                if status == "repaired":
                    count["repaired"] += 1
                    before, after = before + a, after + b
                    with open(dst / "repaired.txt", "a", encoding="utf-8") as log:
                        log.write(f"{f['src']}\t{msg}\n")
                    continue
            count["failed"] += 1
            failures.append(f"{f['src']}\t{msg}")
    except KeyboardInterrupt:
        interrupted = True
        stop.set()
        print("\nStopping...")
    finally:
        pool.shutdown(wait=True)

    if interrupted:
        print("Stopped. Run the script again to continue; finished files will be skipped.")
        return
    print(f"\n\n{count['ok']} converted, {count['skipped']} already done, "
          f"{count['copied']} copied as they were (already tiny), {count['failed']} failed")
    if before:
        print(f"Size: {human(before)} -> {human(after)} ({after / before:.0%} of the original)")
    log = update_failed(dst, [] if count["full"] else jobs, failures)
    if count["repaired"]:
        print(f"{count['repaired']} damaged recordings were repaired. Listen to them before deleting the\n"
              f"originals. List: {dst / 'repaired.txt'}")
    if damaged and not tool and s["repair"]:
        print(f"{len(damaged)} recordings are cut off. To try repairing them, extract untrunc next to this\n"
              "script and run again: https://github.com/anthwlock/untrunc/releases")
    if failures:
        print(f"KEEP the originals of the failed files. List: {log}")
    if count["full"]:
        print("NOT FINISHED: the destination drive is almost full. Free some space or choose another\n"
              "destination, then run again.")
        return
    print("Originals are untouched. Play a few of the new files before deleting anything.")


# ---------- menus ----------

def folder(text):
    text = text.strip().strip("\"'")
    if re.fullmatch(r"[A-Za-z]:", text):
        text += "\\"  # E: means the whole drive
    return Path(text).expanduser().resolve()


def ask_folders(saved):
    while True:
        old = saved.get("src", "")
        text = input("Folder with the recordings" + (f" [{old}]" if old else "") + ": ").strip() or old
        src = folder(text) if text else None
        if src and src.is_dir():
            break
        print("  That folder does not exist.")
    same = str(src) == saved.get("src")
    name = (src.name or "calls") + "_small"
    default = Path(saved["dst"]) if same and saved.get("dst") else (src.with_name(name) if src.name else src / name)
    return src, ask_destination(src, default), same


def ask_destination(src, default):
    print("\nWhere should the small copies go? It can be on another drive, e.g. E:\\Calls")
    while True:
        text = input(f"Destination folder [{default}]: ").strip()
        dst = folder(text) if text else default
        if dst == src:
            print("  Please choose a different folder from the recordings.")
            continue
        if inside(src, dst):  # a whole drive, or a folder that holds the recordings
            dst = dst / ((src.name or "calls") + "_small")
        elif dst == Path(dst.anchor):
            dst = dst / ((src.name or "calls") + "_small")
        try:
            dst.mkdir(parents=True, exist_ok=True)
            probe = dst / ".write_test"
            probe.write_text("x")
            probe.unlink()
        except OSError as e:
            print(f"  I cannot save there: {e}")
            continue
        print(f"  Saving to {dst} ({human(shutil.disk_usage(dst).free)} free)")
        return dst


def ask_split(s):
    print("\nDifferent quality for older and newer calls.\n" + QUALITY_HELP)
    rules = []
    while True:
        upto = ask("Calls up to and including (e.g. 2024, 2024-06, 15-06-2024; Enter to finish): ",
                   lambda t: parse_date(t, True))
        if not upto:
            break
        rules.append([upto, ask("  Quality for those [1]: ", kbps, "1")])
    s["split"] = rules
    if rules:
        s["quality"] = ask(f"Quality for everything newer [{s['quality']}]: ", kbps, s["quality"])
    else:
        print("Using one quality for all calls.")


def describe_quality(s):
    rules = sorted(s["split"], key=lambda r: parse_date(r[0], True))
    parts = [f"up to {d}: {kbps(q)} kbps" for d, q in rules]
    return "; ".join(parts + [("newer: " if parts else "") + f"{kbps(s['quality'])} kbps"])


def show_menu(s, files, jobs):
    dates = f"{s['from'] or 'the beginning'} to {s['to'] or 'now'}" if s["from"] or s["to"] else "all"
    rows = [
        ("1", "Destination", s["dst"]),
        ("2", "Quality (one for all)", describe_quality(s)),
        ("3", "Quality by date", "on" if s["split"] else "off"),
        ("4", "Dates", dates),
        ("5", "Time of day", s["hours"] or "all"),
        ("6", "Only names/numbers", s["name"] or "all"),
        ("7", "Leave out names", s["exclude"] or "none"),
        ("8", "File size (MB)", s["size"] or "all"),
        ("9", "Call length (min)", s["length"] or "all"),
        ("10", "File types", s["types"] or "all"),
        ("11", "Even out volume", "yes" if s["volume"] else "no"),
        ("12", "Redo finished files", "yes" if s["redo"] else "no, skip them"),
        ("13", "Files at the same time", s["workers"]),
        ("14", "Repair damaged files", "no" if not s["repair"] else "yes" if find_untrunc()
         else "untrunc not found (optional)"),
    ]
    print("\n" + "-" * 64)
    for n, label, value in rows:
        print(f" {n:>2}  {label:<24}{value}")
    print("-" * 64)
    print(f"Selected: {len(jobs)} of {len(files)} recordings, {human(sum(f['size'] for f in jobs))}")
    print(f"A = convert   T = test {TEST_COUNT} files   L = list by year   R = reset settings   Q = quit")


def list_years(jobs):
    print()
    for year, n in sorted(Counter(f["when"].year for f in jobs).items()):
        print(f"  {year}: {n:>6} calls  {human(sum(f['size'] for f in jobs if f['when'].year == year)):>10}")
    guessed = sum(not f["named"] for f in jobs)
    if guessed:
        print(f"  Note: {guessed} have no date in their name, so the file's own date was used.\n"
              "  That can be wrong if the file was copied.")


def change(choice, s):
    if choice == "1":
        s["dst"] = ask_destination(s["src"], s["dst"])
    elif choice == "2":
        s["quality"] = ask(f"{QUALITY_HELP}\n  [{s['quality']}] > ", kbps, s["quality"])
        s["split"] = []
    elif choice == "3":
        ask_split(s)
    elif choice == "4":
        print("Write dates as 2024, 2024-06, 2024-06-15 or 15-06-2024, with a time if needed\n"
              "(15-06-2024 14:30). 90d means 90 days ago. Both ends are included.")
        s["from"] = ask_filter("From (Enter = no limit)", parse_date, s["from"])
        s["to"] = ask_filter("Till (Enter = no limit)", lambda t: parse_date(t, True), s["to"])
    elif choice == "5":
        s["hours"] = ask_filter("Time of day, e.g. 09:00-18:00 or 22:00-06:00", parse_hours, s["hours"])
    elif choice == "6":
        s["name"] = ask_filter("Only calls whose name or folder contains, e.g. Mom, 98765", words, s["name"])
    elif choice == "7":
        s["exclude"] = ask_filter("Leave out calls whose name or folder contains, e.g. Bank, Spam",
                                  words, s["exclude"])
    elif choice == "8":
        s["size"] = ask_filter("Size in MB: 2-10, 5- (5 or more), -5 (up to 5)", parse_range, s["size"])
    elif choice == "9":
        s["length"] = ask_filter("Length in minutes: 1-30, 1- (1 or more), -5 (up to 5)", parse_range, s["length"])
    elif choice == "10":
        s["types"] = ask_filter("File types, e.g. m4a, amr", types, s["types"])
    elif choice == "11":
        s["volume"] = not s["volume"]
    elif choice == "12":
        s["redo"] = not s["redo"]
    elif choice == "13":
        def check(t):
            if not 1 <= int(t) <= 64:
                raise ValueError
        s["workers"] = int(ask(f"How many files at the same time (lower = PC stays faster) [{s['workers']}]: ",
                               check, s["workers"]))
    elif choice == "14":
        s["repair"] = not s["repair"]
    else:
        print("Please type one of the numbers or letters shown.")


def save(s):
    try:
        SAVED.write_text(json.dumps({**s, "src": str(s["src"]), "dst": str(s["dst"])}), encoding="utf-8")
    except OSError:
        pass


def load():
    try:
        saved = json.loads(SAVED.read_text(encoding="utf-8"))
        return saved if isinstance(saved, dict) else {}
    except (OSError, ValueError):
        return {}


def enough_space(jobs, s):
    todo = jobs if s["redo"] else [f for f in jobs if not any(c.exists() for c in copies(f, s["dst"]))]
    print(f"\n{len(todo)} to convert, {len(jobs) - len(todo)} already done.")
    if not todo:
        return True
    need, free = estimate(todo, s), shutil.disk_usage(s["dst"]).free
    if need is None:
        return True
    print(f"Estimated size: {human(sum(f['size'] for f in todo))} -> about {human(need)}. "
          f"Free space there: {human(free)}")
    if need * 1.1 + MIN_FREE > free:
        print("WARNING: this may not fit. You can choose another destination, a lower quality or fewer files.")
        return input("Start anyway? (y/N): ").strip().lower() == "y"
    return True


def main():
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("ffmpeg was not found. On Windows, run this, then open a NEW terminal window:\n"
              "    winget install Gyan.FFmpeg")
        return
    saved = load()
    src, dst, same = ask_folders(saved)
    s = {**DEFAULTS, **({k: v for k, v in saved.items() if k in DEFAULTS} if same else {}), "src": src, "dst": dst}
    if any(s[k] != v for k, v in DEFAULTS.items()):
        print("Your settings from last time are loaded. Type R to reset them.")
    print("\nLooking for recordings...")
    files = scan(src, dst)
    if not files:
        print("No audio files found there.")
        return

    jobs = select(files, s)
    while True:
        show_menu(s, files, jobs)
        choice = input("Type a number to change something, or a letter: ").strip().lower()
        if choice == "q":
            return
        if choice == "l":
            list_years(jobs)
            continue
        if choice in ("a", "t"):
            if not jobs:
                print("Nothing is selected. Change the settings first.")
                continue
            save(s)
            if choice == "a":
                if not enough_space(jobs, s):
                    continue
                keep_awake()
                convert_all(jobs, files, s["dst"], s)
                return
            label = "by_date" if s["split"] else f"{kbps(s['quality'])}k"
            convert_all(random.sample(jobs, min(TEST_COUNT, len(jobs))), files,
                        s["dst"].with_name(f"{s['dst'].name}_test_{label}"), {**s, "redo": True})
            print("Listen to those files, then change settings or type A to convert.")
            continue
        if choice == "r":
            s.update(DEFAULTS, split=[])
        else:
            change(choice, s)
            if choice == "1":
                files = scan(src, s["dst"])
        jobs = select(files, s)


def keep_awake():
    if os.name == "nt":  # stop Windows going to sleep while this runs
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(errors="replace")
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")
    if os.name == "nt":
        input("\nPress Enter to close.")
