"""Test corpus for speaker identification. Experiment only — not wired into anything.

ENROLL: two single-speaker speeches per candidate (voiceprint source).
HELDOUT: one speech from a *different* event/channel (ground truth: the candidate).
Interviews: the 26 rows of gold/speakers.csv.
"""
import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CACHE = Path.home() / ".cache/observatoire/speaker_id"
AUDIO = CACHE / "audio"
MODELS = Path.home() / ".cache/observatoire/models"

YT = "https://www.youtube.com/watch?v="

ENROLL = {
    "jordan-bardella": ["vgkh4N9OFiM", "oIZW6ECTSSI"],
    "marine-le-pen": ["3jM21BgsATw", "axv_QAYe4Z8"],
    "gabriel-attal": ["9N4TjppEP28", "lxYh3E-qkDk", "km36JHgX7pY"],
    "bruno-retailleau": ["WRK3jznr3Js", "W95BdEaUWjM"],
    "olivier-faure": ["8voCG-kLQZU", "Uruy08eADD4"],
    "jean-luc-melenchon": ["WHpohBgitRc", "yrjWwsV4zS4"],
    "edouard-philippe": ["tZuZwWpT4ak", "x3M5uM4xtjU"],
}
HELDOUT = {
    "jordan-bardella": "Kk8L1rCGlTQ",
    "marine-le-pen": "TVC8bKnKMLc",
    "gabriel-attal": "isb1Rttzrmw",
    "bruno-retailleau": "h54rsqaW17M",
    "olivier-faure": "qsVslIS4Cz8",
    "jean-luc-melenchon": "2PcaSitVrh4",
    "edouard-philippe": "IhJSEvj1FnQ",
}

# My reading of each title, NOT a label by ear. "present" = the named candidate
# should be heard at length; "absent" = the title names someone else as the
# speaker (editorialist, analyst, another politician); "?" = can't tell.
TITLE_EXPECT = {
    1: "?", 2: "absent", 3: "?", 4: "?", 5: "absent", 6: "absent", 7: "?", 8: "?",
    9: "?", 10: "?", 11: "absent", 12: "present", 13: "absent", 14: "present",
    15: "present", 16: "?", 17: "?", 18: "?", 19: "absent", 20: "?", 21: "?",
    22: "absent", 23: "present", 24: "present", 25: "present", 26: "present",
}


def interviews() -> list[dict]:
    rows = list(csv.DictReader((ROOT / "gold/speakers.csv").open(encoding="utf-8")))
    for r in rows:
        r["id"] = r["url"].split("v=")[1]
        r["expect"] = TITLE_EXPECT[int(r["n"])]
    return rows


def all_ids() -> list[str]:
    ids = [v for vs in ENROLL.values() for v in vs] + list(HELDOUT.values())
    return ids + [r["id"] for r in interviews()]
