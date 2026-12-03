#!/usr/bin/env python3
"""Full-history conversation health scan -- same detectors as
health_snapshot.py (which only scans a 24h rolling window for the
dashboard) but with no time cutoff, for a real forensic review across
every user's full history. Read-only, writes nothing.
"""
import json, os, re
from pathlib import Path

BASE = Path(os.path.expanduser("~/levi-webui"))
CONV_DIR = BASE / "conversations"

REPETITION_MIN_CHARS = 800
REPETITION_MAX_UNIQUE_RATIO = 0.4
NOPUNCT_RUN_MAX = 800
_BREAK_CHARS = ".!?\n:;|\u3002\uff01\uff1f"

def longest_nobreak_run(text):
    longest = run = 0
    for ch in text:
        if ch in _BREAK_CHARS:
            run = 0
        else:
            run += 1
            longest = max(longest, run)
    return longest

FRUSTRATION = re.compile(
    r"\b(that'?s wrong|not working|doesn'?t work|still not|not right|"
    r"no that'?s not|broken|frustrat|annoying|ugh\b|useless|"
    r"i already (said|told)|try again|that'?s not what|incorrect|"
    r"stop (doing|saying)|wtf|this is (wrong|bad)|forget it|nevermind)\b",
    re.IGNORECASE,
)
ERROR_SHAPED = re.compile(
    r"\b(error|traceback|exception|i (cannot|can't|am unable)|"
    r"something went wrong|failed to|502|500 internal|connection reset)\b",
    re.IGNORECASE,
)

def flat(content):
    if isinstance(content, list):
        return " ".join(str(x) for x in content)
    return str(content or "")

def scan():
    totals = {"users_scanned": 0, "conversations_scanned": 0}
    counts = {"broken_replies": 0, "error_shaped_replies": 0, "degenerate_repetition": 0,
              "word_salad_no_breaks": 0, "thinking_degenerate": 0, "frustration": 0}
    flagged = []
    for user in sorted(os.listdir(CONV_DIR)):
        udir = CONV_DIR / user
        if not udir.is_dir():
            continue
        totals["users_scanned"] += 1
        for fname in os.listdir(udir):
            if not fname.endswith(".json"):
                continue
            path = udir / fname
            try:
                d = json.loads(path.read_text())
            except Exception as e:
                flagged.append({"user": user, "file": fname, "title": "", "kind": "unparseable", "detail": str(e)})
                continue
            totals["conversations_scanned"] += 1
            title = (d.get("title") or "")[:60]
            for i, m in enumerate(d.get("messages", [])):
                role = m.get("role")
                text = flat(m.get("content"))
                if role == "assistant":
                    if not text.strip():
                        counts["broken_replies"] += 1
                        flagged.append({"user": user, "file": fname, "title": title, "kind": "broken_reply", "detail": f"msg#{i} empty"})
                    elif ERROR_SHAPED.search(text[:300]):
                        counts["error_shaped_replies"] += 1
                        flagged.append({"user": user, "file": fname, "title": title, "kind": "error_shaped", "detail": f"msg#{i}: " + text[:140]})
                    if len(text) > REPETITION_MIN_CHARS:
                        words = text.split()
                        if words and len(set(w.lower() for w in words)) / len(words) < REPETITION_MAX_UNIQUE_RATIO:
                            counts["degenerate_repetition"] += 1
                            flagged.append({"user": user, "file": fname, "title": title, "kind": "degenerate_repetition", "detail": f"msg#{i}: " + text[:140]})
                        run_len = longest_nobreak_run(text)
                        if run_len > NOPUNCT_RUN_MAX:
                            counts["word_salad_no_breaks"] += 1
                            flagged.append({"user": user, "file": fname, "title": title, "kind": "word_salad_no_breaks", "detail": f"msg#{i} {run_len}-char run: " + text[:120]})
                    think_text = flat(m.get("thinking"))
                    if len(think_text) > REPETITION_MIN_CHARS:
                        think_run = longest_nobreak_run(think_text)
                        think_words = think_text.split()
                        think_ratio = (len(set(w.lower() for w in think_words)) / len(think_words)) if think_words else 1.0
                        if think_run > NOPUNCT_RUN_MAX or think_ratio < REPETITION_MAX_UNIQUE_RATIO:
                            counts["thinking_degenerate"] += 1
                            flagged.append({"user": user, "file": fname, "title": title, "kind": "thinking_degenerate",
                                             "detail": f"msg#{i} run={think_run} unique_ratio={think_ratio:.2f}: " + think_text[:150]})
                elif role == "user":
                    if FRUSTRATION.search(text):
                        counts["frustration"] += 1
                        flagged.append({"user": user, "file": fname, "title": title, "kind": "frustration", "detail": f"msg#{i}: " + text[:150]})
    return totals, counts, flagged

if __name__ == "__main__":
    totals, counts, flagged = scan()
    print("TOTALS:", totals)
    print("COUNTS:", counts)
    print()
    for f in flagged:
        print(f)
