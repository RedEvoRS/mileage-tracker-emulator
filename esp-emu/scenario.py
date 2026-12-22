#!/usr/bin/env python3
"""Run declarative TOML scenarios against esp-emu/run.py locally."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import fnmatch
import json
import math
import os
from pathlib import Path
import queue
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
import xml.etree.ElementTree as ET

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from mkfat32 import Fat32Reader
import viewer_sim

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ROUTE, DEVICE_ID, BOARD_PREFIX = "routes/quick_trip.route", "emu-01", "scn-"
STREAMS = ("serial", "board", "server", "viewer", "control", "runner", "gps")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,27}")
DEFINE_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}(=[0-9]{1,10})?")
CODE_RE = re.compile(r"^[Ee]?([1-9][0-9]{3})$")
REF_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
ISO_UTC_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})")
TRANSITIONS = frozenset({"raise", "clear", "repeat", "notice"})
TAGGED_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}) \[([a-z]+)\] (.*)$")
MONTH_RE = re.compile(r"\d{4}-\d{2}")
YEAR_RE = re.compile(r"\d{4}")
OLED_LIT = frozenset("▀▄█")
TOP_KEYS = frozenset({
    "name", "description", "route", "board_sim", "fast", "sd", "sd_free_kib", "gdb_wifi", "defines",
    "start_utc", "display_tz", "gps_seed", "gps_fix_seconds",
    "timeout", "build_timeout", "slow", "known_failure", "forbid_serial", "step",
})
MAX_GPS_SEED = 2**63 - 1  # the same limit as run.py
MAX_GPS_FIX_SECONDS = 3600  # the same limit as run.py
MAX_SD_FREE_KIB = 200 * 1024  # the same limit as run.py
ACTIONS = frozenset({"do", "wait", "sleep", "check", "restart"})


class ValidationError(ValueError):
    pass


class StepFailure(Exception):
    def __init__(self, step_label: str, expected: str, stream: str | None = None):
        super().__init__(f"{step_label}: {expected}")
        self.step_label, self.expected, self.stream = step_label, expected, stream


@dataclass
class Scenario:
    path: Path
    name: str
    description: str
    route: Path
    board_sim: bool
    fast: bool
    timeout: float
    build_timeout: float
    slow: bool
    known_failure: str
    forbid_serial: list[re.Pattern[str]]
    steps: list[dict[str, object]]
    sd: bool = True
    defines: list[str] = field(default_factory=list)
    start_utc: str | None = None
    display_tz: str | None = None
    gps_seed: int = 0
    gps_fix_seconds: int | None = None
    sd_free_kib: int | None = None
    gdb_wifi: bool = False

    @property
    def board(self) -> str:
        return f"{BOARD_PREFIX}{self.name}"


@dataclass
class RunResult:
    scenario: Scenario
    status: str
    elapsed: float
    failure: StepFailure | None = None
    tail: list[str] = field(default_factory=list)
    tail_stream: str = "serial"
    log_path: Path | None = None
    build_error: str | None = None
    build_log: str | None = None


def _check_keys(table: dict, allowed: set[str] | frozenset[str], where: str) -> None:
    if extra := sorted(set(table) - allowed):
        raise ValidationError(f"{where}: unknown key(s): {', '.join(extra)}")


def _num(v: object, where: str, allow_zero: bool = False) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ValidationError(f"{where}: must be a finite number")
    if (v < 0) if allow_zero else (v <= 0):
        raise ValidationError(f"{where}: must be {'>= 0' if allow_zero else '> 0'}")
    return float(v)


def _int(v: object, minimum: int, where: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < minimum:
        raise ValidationError(f"{where}: must be an integer >= {minimum}")
    return v


def _gps_seed(v: object, where: str) -> int:
    if (seed := _int(v, 0, where)) > MAX_GPS_SEED:
        raise ValidationError(f"{where}: must be at most {MAX_GPS_SEED}")
    return seed


def _sd_free_kib(v: object, where: str) -> int:
    if (kib := _int(v, 0, where)) > MAX_SD_FREE_KIB:
        raise ValidationError(f"{where}: must be at most {MAX_SD_FREE_KIB}")
    return kib


def _gps_fix_seconds(v: object, where: str) -> int:
    if (seconds := _int(v, 0, where)) > MAX_GPS_FIX_SECONDS:
        raise ValidationError(f"{where}: must be at most {MAX_GPS_FIX_SECONDS}")
    return seconds


def _bool(v: object, where: str) -> bool:
    if not isinstance(v, bool):
        raise ValidationError(f"{where}: must be a boolean")
    return v


def _str(v: object, where: str) -> str:
    if not isinstance(v, str) or not v.strip():
        raise ValidationError(f"{where}: must be a non-empty string")
    return v


def _regex(v: object, where: str) -> re.Pattern[str]:
    text = _str(v, where)
    try:
        return re.compile(text)
    except re.error as exc:
        raise ValidationError(f"{where}: invalid regex {text!r}: {exc}") from None


def _stream(v: object, where: str) -> str:
    if not isinstance(v, str) or v not in STREAMS:
        raise ValidationError(f"{where}: must be one of {', '.join(STREAMS)}")
    return v


def _code(v: object, where: str) -> int:
    if not isinstance(v, bool) and isinstance(v, int) and 1000 <= v <= 9999:
        return v
    if isinstance(v, str) and (m := CODE_RE.match(v.strip())):
        return int(m.group(1))
    raise ValidationError(f"{where}: invalid diagnostic code {v!r}")


def _codes(v: object, where: str) -> list[int]:
    if not isinstance(v, list):
        raise ValidationError(f"{where}: must be a list of diagnostic codes")
    return [_code(item, f"{where}[{i}]") for i, item in enumerate(v)]


def _ref_name(v: object, where: str) -> str:
    text = _str(v, where).strip()
    if not REF_NAME_RE.fullmatch(text):
        raise ValidationError(f"{where}: ref name {text!r} must match [a-z0-9][a-z0-9_-]{{0,31}}")
    return text


def _min_counters(v: object, where: str) -> dict[int, int]:
    if not isinstance(v, dict) or not v:
        raise ValidationError(f"{where}: must be a non-empty table of code = count")
    return {_code(code, f"{where}.{code}"): _int(count, 1, f"{where}.{code}") for code, count in v.items()}


def _event_matches(v: object, where: str) -> list[dict[str, object]]:
    if not isinstance(v, list) or not v:
        raise ValidationError(f"{where}: must be a non-empty list of event match tables")
    out: list[dict[str, object]] = []
    for i, item in enumerate(v):
        loc = f"{where}[{i}]"
        if not isinstance(item, dict):
            raise ValidationError(f"{loc}: must be a table")
        _check_keys(item, {"code", "transition", "context"}, loc)
        if "code" not in item:
            raise ValidationError(f"{loc}: missing required key 'code'")
        if "transition" not in item and "context" not in item:
            raise ValidationError(f"{loc}: must specify 'transition' and/or 'context'")
        rule: dict[str, object] = {"code": _code(item["code"], f"{loc}.code")}
        if "transition" in item:
            trans = _str(item["transition"], f"{loc}.transition").strip()
            if trans not in TRANSITIONS:
                raise ValidationError(f"{loc}.transition: must be one of {', '.join(sorted(TRANSITIONS))}")
            rule["transition"] = trans
        if "context" in item:
            ctx = item["context"]
            if not isinstance(ctx, dict) or not ctx:
                raise ValidationError(f"{loc}.context: must be a non-empty table")
            parsed_ctx: dict[str, object] = {}
            for k, val in ctx.items():
                if not isinstance(k, str) or not k.strip():
                    raise ValidationError(f"{loc}.context: keys must be non-empty strings")
                if not isinstance(val, (str, int, bool)):
                    raise ValidationError(f"{loc}.context.{k}: must be a string, integer or boolean")
                parsed_ctx[k] = val
            rule["context"] = parsed_ctx
        out.append(rule)
    return out


def _str_list(v: object, where: str, non_empty: bool = False) -> list[str]:
    if not isinstance(v, list) or (non_empty and not v):
        raise ValidationError(f"{where}: must be a {'non-empty ' if non_empty else ''}list of strings")
    return [_str(item, f"{where}[{i}]") for i, item in enumerate(v)]


def _norm_paths(v: object, where: str) -> list[str]:
    return ["/" + p.lstrip("/") for p in _str_list(v, where)]


def _regex_list(v: object, where: str, non_empty: bool = False) -> list[re.Pattern[str]]:
    return [_regex(p, f"{where}[{i}]") for i, p in enumerate(_str_list(v, where, non_empty))]


def _defines(v: object, where: str) -> list[str]:
    if not isinstance(v, list):
        raise ValidationError(f"{where}: must be a list of defines")
    out: list[str] = []
    for i, item in enumerate(v):
        if not isinstance(item, str) or not DEFINE_RE.fullmatch(item):
            raise ValidationError(f"{where}[{i}]: invalid define {item!r} (use NAME or NAME=NUMBER)")
        out.append(item)
    return out


def _start_utc(v: object, where: str) -> str:
    if not isinstance(v, str):
        raise ValidationError(f"{where}: must be an ISO-8601 UTC string ending in 'Z'")
    try:
        viewer_sim.parse_start_utc(v)
    except ValueError as exc:
        raise ValidationError(f"{where}: {exc}") from None
    return v


def _display_tz(v: object, where: str) -> str:
    if not isinstance(v, str):
        raise ValidationError(f"{where}: must be an IANA timezone string")
    try:
        return viewer_sim.validate_display_tz(v)
    except ValueError as exc:
        raise ValidationError(f"{where}: {exc}") from None


def _year_key(k: object, where: str) -> str:
    if not isinstance(k, str) or not YEAR_RE.fullmatch(k) or int(k) == 0:
        raise ValidationError(f"{where}: year key {k!r} must be a 4-digit year")
    return k


def _year_miles(v: object, where: str) -> dict[str, tuple[float, float]]:
    if not isinstance(v, dict) or not v:
        raise ValidationError(f"{where}: must be a non-empty table mapping year to [min, max]")
    out: dict[str, tuple[float, float]] = {}
    for k, bounds in v.items():
        year = _year_key(k, where)
        if not isinstance(bounds, list) or len(bounds) != 2:
            raise ValidationError(f"{where}.{year}: must be a 2-element [min, max] list")
        lo = _num(bounds[0], f"{where}.{year}[0]", allow_zero=True)
        hi = _num(bounds[1], f"{where}.{year}[1]", allow_zero=True)
        if lo > hi:
            raise ValidationError(f"{where}.{year}: min ({lo}) must be <= max ({hi})")
        out[year] = (lo, hi)
    return out


def _new_year_splits(v: object, where: str) -> int | dict[str, int]:
    if isinstance(v, dict):
        if not v:
            raise ValidationError(f"{where}: must be a non-empty table or integer >= 0")
        return {_year_key(k, where): _int(val, 0, f"{where}.{k}") for k, val in v.items()}
    return _int(v, 0, where)


def _bounds(v: object, where: str, *, allow_zero: bool = True) -> tuple[float, float]:
    if not isinstance(v, list) or len(v) != 2:
        raise ValidationError(f"{where}: must be a 2-element [min, max] list")
    lo = _num(v[0], f"{where}[0]", allow_zero=allow_zero)
    hi = _num(v[1], f"{where}[1]", allow_zero=allow_zero)
    if lo > hi:
        raise ValidationError(f"{where}: min ({lo}) must be <= max ({hi})")
    return (lo, hi)


def _month_folders(v: object, where: str) -> list[str]:
    items = _str_list(v, where, non_empty=True)
    for i, item in enumerate(items):
        if not MONTH_RE.fullmatch(item) or int(item[:4]) == 0 or not 1 <= int(item[5:]) <= 12:
            raise ValidationError(f"{where}[{i}]: month folder {item!r} must be YYYY-MM with month 01-12")
    if len(set(items)) != len(items):
        raise ValidationError(f"{where}: month folders must not repeat")
    return sorted(items)


def _calendar_date(v: object, where: str) -> str:
    text = _str(v, where).strip()
    try:
        if not viewer_sim.DATE_RE.fullmatch(text):
            raise ValueError
        date.fromisoformat(text)
    except ValueError:
        raise ValidationError(f"{where}: date {text!r} must be a real YYYY-MM-DD date") from None
    return text


def _utc_offset(v: object, where: str) -> str:
    """+-HH:MM no further out than 14:00, the largest offset any zone uses."""
    text = _str(v, where).strip()
    if not viewer_sim.ISO_OFFSET_RE.fullmatch(text):
        raise ValidationError(f"{where}: offset {text!r} must match +-HH:MM")
    minutes = int(text[1:3]) * 60 + int(text[4:6])
    if int(text[4:6]) > 59 or minutes > 14 * 60:
        raise ValidationError(f"{where}: offset {text!r} must be within +-14:00 with minutes 00-59")
    return text


def _trip_rows(v: object, where: str) -> list[dict[str, object]]:
    if not isinstance(v, list) or not v:
        raise ValidationError(f"{where}: must be a non-empty list of trip row tables")
    allowed = {"year", "index", "start_date", "end_date", "start_offset", "end_offset",
               "duration_minutes", "timing_status", "date_contains"}
    out: list[dict[str, object]] = []
    for i, item in enumerate(v):
        loc = f"{where}[{i}]"
        if not isinstance(item, dict):
            raise ValidationError(f"{loc}: must be a table")
        _check_keys(item, allowed, loc)
        if "year" not in item:
            raise ValidationError(f"{loc}: missing required key 'year'")
        rule: dict[str, object] = {"year": _year_key(item["year"], f"{loc}.year")}
        if "index" in item:
            rule["index"] = _int(item["index"], 0, f"{loc}.index")
        for key in ("start_date", "end_date"):
            if key in item:
                rule[key] = _calendar_date(item[key], f"{loc}.{key}")
        for key in ("start_offset", "end_offset"):
            if key in item:
                rule[key] = _utc_offset(item[key], f"{loc}.{key}")
        if "duration_minutes" in item:
            rule["duration_minutes"] = _bounds(item["duration_minutes"], f"{loc}.duration_minutes")
        if "timing_status" in item:
            status = _str(item["timing_status"], f"{loc}.timing_status").strip()
            if status not in ("complete", "partial", "untimed"):
                raise ValidationError(f"{loc}.timing_status: must be complete, partial or untimed")
            rule["timing_status"] = status
        if "date_contains" in item:
            rule["date_contains"] = _str(item["date_contains"], f"{loc}.date_contains")
        if len(rule) == 1 or (len(rule) == 2 and "index" in rule):
            raise ValidationError(f"{loc}: must specify at least one row assertion")
        out.append(rule)
    return out


CHECK_FIELDS = {
    "events": {
        "snapshot_accepted": _bool, "no_active": _bool,
        "raised": _codes, "cleared": _codes, "active": _codes, "absent": _codes,
        "match": _event_matches, "min_counters": _min_counters,
        "latest_boot": _bool,
        "within": lambda v, w: _num(v, w),
    },
    "trips": {
        "count": lambda v, w: _int(v, 0, w), "min_count": lambda v, w: _int(v, 0, w),
        "max_gpx_bytes": lambda v, w: _int(v, 1, w),
        "min_distance_miles": lambda v, w: _num(v, w, True),
        "max_distance_miles": lambda v, w: _num(v, w, True),
        "min_total_distance_miles": lambda v, w: _num(v, w, True),
        "month_folders": _month_folders,
        "duration_seconds": _bounds,
        "crosses_utc": _start_utc,
        "crosses_ref": _ref_name,
        "end_ref": _ref_name,
        "end_max_lag_seconds": lambda v, w: _num(v, w, True),
        "end_max_lead_seconds": lambda v, w: _num(v, w, True),
        "max_point_gap_seconds": lambda v, w: _num(v, w),
        "trip_index": lambda v, w: _int(v, 0, w),
    },
    "sd": {
        "present": _norm_paths, "absent": _norm_paths,
        "file": lambda v, w: "/" + _str(v, w).lstrip("/"), "contains": _str, "regex": _regex,
    },
    "oled": {"exists": _bool, "blank": _bool, "contains": _str, "not_contains": _str, "regex": _regex},
    "forbid": {"patterns": lambda v, w: _regex_list(v, w, True), "stream": _stream},
    "viewer": {
        "year_miles": _year_miles,
        "shared_trips": lambda v, w: _int(v, 0, w),
        "shares_match_total": _bool,
        "new_year_splits": _new_year_splits,
        "trip_rows": _trip_rows,
    },
}


def _validate_step(raw: object, index: int, quit_seen: bool) -> tuple[dict[str, object], bool]:
    where = f"step {index}"
    if not isinstance(raw, dict):
        raise ValidationError(f"{where}: must be a table")
    found = sorted(ACTIONS & set(raw))
    if len(found) != 1:
        raise ValidationError(f"{where}: must set exactly one of do, wait, sleep, check, restart")
    action = found[0]
    if action == "do":
        _check_keys(raw, {"do", "expect", "match", "timeout", "capture_utc"}, where)
        if quit_seen:
            raise ValidationError(f"{where}: cannot run 'do' after 'do = \"quit\"'")
        cmd = _str(raw["do"], f"{where}.do").strip()
        is_quit = cmd.lower() == "quit"
        if is_quit and "capture_utc" in raw:
            raise ValidationError(f"{where}: 'capture_utc' cannot be used with 'do = \"quit\"'")
        return {"action": "do", "do": cmd, "expect": _str(raw.get("expect", "ok"), f"{where}.expect"),
                "match": _regex(raw["match"], f"{where}.match") if "match" in raw else None,
                "timeout": _num(raw.get("timeout", 30.0), f"{where}.timeout"), "is_quit": is_quit,
                "capture_utc": _ref_name(raw["capture_utc"], f"{where}.capture_utc") if "capture_utc" in raw else None}, is_quit
    if action == "wait":
        _check_keys(raw, {"wait", "stream", "timeout", "count", "capture_utc", "with_previous"}, where)
        if quit_seen:
            raise ValidationError(f"{where}: cannot run 'wait' after 'do = \"quit\"'")
        return {"action": "wait", "pattern": _regex(raw["wait"], f"{where}.wait"),
                "stream": _stream(raw.get("stream", "serial"), f"{where}.stream"),
                "timeout": _num(raw.get("timeout", 60.0), f"{where}.timeout"),
                "count": _int(raw.get("count", 1), 1, f"{where}.count"),
                "with_previous": _bool(raw.get("with_previous", False), f"{where}.with_previous"),
                "capture_utc": _ref_name(raw["capture_utc"], f"{where}.capture_utc") if "capture_utc" in raw else None}, quit_seen
    if action == "sleep":
        _check_keys(raw, {"sleep"}, where)
        return {"action": "sleep", "sleep": _num(raw["sleep"], f"{where}.sleep")}, quit_seen
    if action == "restart":
        _check_keys(raw, {"restart", "defines"}, where)
        if raw["restart"] is not True:
            raise ValidationError(f"{where}.restart: must be true")
        if not quit_seen:
            raise ValidationError(f"{where}: 'restart' must follow 'do = \"quit\"'")
        return {"action": "restart", "defines": _defines(raw.get("defines", []), f"{where}.defines")}, False

    kind = raw["check"]
    if not isinstance(kind, str) or kind not in CHECK_FIELDS:
        raise ValidationError(f"{where}.check: must be one of {', '.join(sorted(CHECK_FIELDS))}")
    spec = CHECK_FIELDS[kind]
    _check_keys(raw, {"check", *spec}, f"{where} ({kind})")
    if len(raw) == 1:
        raise ValidationError(f"{where} ({kind}): must specify at least one assertion")
    out: dict[str, object] = {"action": "check", "check": kind}
    for k, parse in spec.items():
        if k in raw:
            out[k] = parse(raw[k], f"{where}.{k}")
    if "within" in out:
        if quit_seen:
            raise ValidationError(f"{where} (events): 'within' polls the running board, so it must come before do = \"quit\"")
        if len(raw) == 2:
            raise ValidationError(f"{where} (events): 'within' needs at least one assertion")
    if kind == "events" and out.get("latest_boot") and not any(k in out for k in ("raised", "cleared", "absent", "match")):
        raise ValidationError(f"{where} (events): 'latest_boot' scopes 'raised', 'cleared', 'absent' or 'match'; set one")
    if kind == "trips":
        if any(k in out for k in ("end_max_lag_seconds", "end_max_lead_seconds")) and "end_ref" not in out:
            raise ValidationError(f"{where} (trips): 'end_max_lag_seconds'/'end_max_lead_seconds' require 'end_ref'")
        if "trip_index" in out and not any(k in out for k in ("end_ref", "crosses_ref", "max_point_gap_seconds", "duration_seconds")):
            raise ValidationError(f"{where} (trips): 'trip_index' requires 'end_ref', 'crosses_ref', 'max_point_gap_seconds' or 'duration_seconds'")
    if kind == "sd" and ("file" in out) != ("contains" in out or "regex" in out):
        raise ValidationError(f"{where} (sd): 'file' must be paired with 'contains' and/or 'regex'")
    if kind == "forbid":
        if "patterns" not in out:
            raise ValidationError(f"{where} (forbid): missing required key 'patterns'")
        out.setdefault("stream", "serial")
    if kind == "viewer":
        if "year_miles" not in out:
            raise ValidationError(f"{where} (viewer): missing required key 'year_miles'")
        years = set(out["year_miles"])
        if ("shared_trips" in out or out.get("shares_match_total")) and len(years) < 2:
            raise ValidationError(f"{where} (viewer): 'shared_trips'/'shares_match_total' require at least two years")
        if isinstance(out.get("new_year_splits"), dict) and not set(out["new_year_splits"]).issubset(years):
            raise ValidationError(f"{where} (viewer): 'new_year_splits' years must be listed in 'year_miles'")
        if "trip_rows" in out:
            row_years = {str(r["year"]) for r in out["trip_rows"]}
            if not row_years.issubset(years):
                raise ValidationError(f"{where} (viewer): 'trip_rows' years must be listed in 'year_miles'")
    return out, quit_seen


def load_scenario(path: Path, root: Path = ROOT) -> Scenario:
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValidationError(f"{path}: {exc}") from None
    _check_keys(raw, TOP_KEYS, str(path))
    for req in ("name", "description", "step"):
        if req not in raw:
            raise ValidationError(f"{path}: missing required key '{req}'")
    name = _str(raw["name"], f"{path}: name").strip()
    if not NAME_RE.fullmatch(name):
        raise ValidationError(f"{path}: name {name!r} must match [a-z0-9][a-z0-9_-]{{0,27}}")
    route_str = _str(raw.get("route", DEFAULT_ROUTE), f"{path}: route")
    route = Path(route_str) if Path(route_str).is_absolute() else root / route_str
    if not route.is_file():
        raise ValidationError(f"{path}: route file not found: {route_str}")
    known_failure = raw.get("known_failure", "")
    if not isinstance(known_failure, str):
        raise ValidationError(f"{path}: known_failure must be a string")
    raw_steps = raw["step"]
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValidationError(f"{path}: 'step' must be a non-empty array of tables")
    steps, quit_seen, captured = [], False, set()
    for idx, item in enumerate(raw_steps, 1):
        try:
            parsed, quit_seen = _validate_step(item, idx, quit_seen)
            if parsed.get("with_previous") and not (steps and steps[-1]["action"] == "wait"):
                raise ValidationError(f"step {idx}: 'with_previous' needs a 'wait' step right before it")
            if parsed["action"] in ("wait", "do") and parsed.get("capture_utc"):
                captured.add(str(parsed["capture_utc"]))
            if parsed["action"] == "check" and parsed["check"] == "trips":
                for ref_key in ("end_ref", "crosses_ref"):
                    if ref_key in parsed and parsed[ref_key] not in captured:
                        raise ValidationError(f"step {idx} (trips): {ref_key} {parsed[ref_key]!r} not captured by an earlier wait/do step")
        except ValidationError as exc:
            raise ValidationError(f"{path}: {exc}") from None
        steps.append(parsed)
    return Scenario(
        path=path, name=name, description=_str(raw["description"], f"{path}: description").strip(),
        route=route.resolve(), board_sim=_bool(raw.get("board_sim", False), f"{path}: board_sim"),
        fast=_bool(raw.get("fast", True), f"{path}: fast"), sd=_bool(raw.get("sd", True), f"{path}: sd"),
        timeout=_num(raw.get("timeout", 300.0), f"{path}: timeout"),
        build_timeout=_num(raw.get("build_timeout", 600.0), f"{path}: build_timeout"),
        slow=_bool(raw.get("slow", False), f"{path}: slow"), known_failure=known_failure.strip(),
        forbid_serial=_regex_list(raw.get("forbid_serial", []), f"{path}: forbid_serial"), steps=steps,
        defines=_defines(raw.get("defines", []), f"{path}: defines"),
        start_utc=_start_utc(raw["start_utc"], f"{path}: start_utc") if "start_utc" in raw else None,
        display_tz=_display_tz(raw["display_tz"], f"{path}: display_tz") if "display_tz" in raw else None,
        gps_seed=_gps_seed(raw.get("gps_seed", 0), f"{path}: gps_seed"),
        gps_fix_seconds=_gps_fix_seconds(raw["gps_fix_seconds"], f"{path}: gps_fix_seconds")
        if "gps_fix_seconds" in raw else None,
        sd_free_kib=_sd_free_kib(raw["sd_free_kib"], f"{path}: sd_free_kib") if "sd_free_kib" in raw else None,
        gdb_wifi=_bool(raw.get("gdb_wifi", False), f"{path}: gdb_wifi"),
    )


def select_scenarios(paths: list[Path], *, run_all: bool, include_slow: bool,
                     scenarios_dir: Path, root: Path = ROOT) -> list[Scenario]:
    if bool(paths) == bool(run_all):
        raise ValidationError("Specify scenario file path(s) or --all (not both)")
    candidates = sorted(scenarios_dir.glob("*.toml")) if run_all else paths
    if run_all and not candidates:
        raise ValidationError(f"No .toml scenario files found in {scenarios_dir}")
    loaded = [load_scenario(p, root=root) for p in candidates]
    return [s for s in loaded if not s.slow] if (run_all and not include_slow) else loaded


def build_failure(lines: list[str]) -> tuple[str | None, str | None]:
    """The first compiler error and saved compile log that run.py prints when a build fails."""
    error = log = None
    for line in lines:
        if line.startswith("Build error: "):
            error = line.removeprefix("Build error: ")
        elif line.startswith("Build log: "):
            log = line.removeprefix("Build log: ")
    return error, log


def latest_run_log(state_dir: Path) -> Path | None:
    logs_dir = state_dir / "logs"
    logs = [p for p in logs_dir.glob("*.log") if p.name != "esp-emu.log"] if logs_dir.is_dir() else []
    return max(logs, key=lambda p: p.name) if logs else None


def _parse_iso_utc(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _snapshot(snapshot_json: object) -> dict[str, object]:
    try:
        snapshot = json.loads(snapshot_json) if isinstance(snapshot_json, str) else None
    except ValueError:
        return {}
    return snapshot if isinstance(snapshot, dict) else {}


def _snapshot_boot(snapshot_json: object) -> str | None:
    boot = _snapshot(snapshot_json).get("boot_id")
    return boot if isinstance(boot, str) and boot else None


def check_events(state_dir: Path, step: dict[str, object], label: str) -> None:
    """Check the ingest's diagnostics DB.

    `latest_boot` limits the event-history assertions (raised, cleared, absent,
    match) to the boot named by the newest accepted check-in, so records an
    earlier boot left behind can't satisfy them. Conditions (active, no_active,
    and the state half of cleared/absent) always come from that check-in.
    """
    db_path = state_dir / "data/diagnostics/events.db"
    if not db_path.is_file():
        if step.get("snapshot_accepted") is True or any(step.get(k) for k in ("raised", "cleared", "active", "match", "min_counters", "latest_boot")):
            raise StepFailure(label, f"diagnostics database missing at {db_path}")
        return
    latest_boot = None
    try:
        with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as db:
            row = db.execute("SELECT status_sequence, snapshot_json FROM devices WHERE device_id=?", (DEVICE_ID,)).fetchone()
            status_seq, snapshot_json = row or (0, None)
            status_seq = status_seq or 0
            if step.get("latest_boot"):
                latest_boot = _snapshot_boot(snapshot_json)
            ev_rows = db.execute("SELECT code, boot_id, canonical_json FROM events WHERE device_id=?", (DEVICE_ID,)).fetchall()
            cond_rows = db.execute("SELECT code, state FROM device_conditions WHERE device_id=?", (DEVICE_ID,)).fetchall()
    except sqlite3.Error as exc:
        raise StepFailure(label, f"cannot read diagnostics db: {exc}") from None
    if step.get("latest_boot") and latest_boot is None:
        raise StepFailure(label, "an accepted check-in naming the latest boot (none yet)")
    scope = f" in latest boot {latest_boot[:8]}" if latest_boot else ""
    transitions: dict[int, set[str]] = {}
    parsed_events: dict[int, list[dict[str, object]]] = {}
    for code, boot_id, raw_json in ev_rows:
        if latest_boot is not None and boot_id != latest_boot:
            continue
        try:
            payload = json.loads(raw_json)
            if not isinstance(payload, dict):
                payload = {}
        except ValueError:
            payload = {}
        transitions.setdefault(int(code), set()).add(str(payload.get("transition", "")))
        parsed_events.setdefault(int(code), []).append(payload)
    conditions = {int(c): str(st) for c, st in cond_rows}
    active = sorted(c for c, st in conditions.items() if st == "active")
    if "snapshot_accepted" in step and (status_seq > 0) != step["snapshot_accepted"]:
        raise StepFailure(label, f"snapshot_accepted={step['snapshot_accepted']} (status_sequence={status_seq})")
    for code in step.get("raised", ()):
        if not (transitions.get(code, set()) & {"raise", "notice"}):
            raise StepFailure(label, f"E{code} raised/notice{scope} (seen: {sorted(transitions.get(code, ()))})")
    for code in step.get("cleared", ()):
        if "clear" not in transitions.get(code, set()) or conditions.get(code) == "active":
            raise StepFailure(label, f"E{code} cleared{scope} (transitions={sorted(transitions.get(code, ()))}, state={conditions.get(code)!r})")
    for code in step.get("active", ()):
        if conditions.get(code) != "active":
            raise StepFailure(label, f"E{code} active (state={conditions.get(code)!r}, active={active})")
    for code in step.get("absent", ()):
        if (transitions.get(code, set()) & {"raise", "repeat", "notice"}) or conditions.get(code) == "active":
            raise StepFailure(label, f"E{code} absent{scope} (transitions={sorted(transitions.get(code, ()))}, state={conditions.get(code)!r})")
    counters = _snapshot(snapshot_json).get("counters") or {}
    for code, least in step.get("min_counters", {}).items():
        if (count := counters.get(str(code), 0)) < least:
            raise StepFailure(label, f"E{code} counted at least {least} times in the newest check-in (got {count})")
    for rule in step.get("match", ()):
        code = int(rule["code"])
        want_trans = rule.get("transition")
        want_ctx = rule.get("context") or {}
        candidates = parsed_events.get(code, ())
        matched = any(
            (want_trans is None or ev.get("transition") == want_trans)
            and isinstance(ev.get("context"), dict)
            and all(k in ev["context"] and type(ev["context"][k]) is type(v) and ev["context"][k] == v
                    for k, v in want_ctx.items())
            for ev in candidates
        )
        if not matched:
            seen = [(ev.get("transition"), ev.get("context")) for ev in candidates]
            raise StepFailure(label, f"E{code} matching transition={want_trans!r} context={want_ctx!r}{scope} (seen: {seen})")
    if step.get("no_active") is True and active:
        raise StepFailure(label, f"no active fault conditions (found active: {active})")


def poll_check(check, args: tuple, driver, within: float, deadline: float, label: str) -> None:
    """Re-run `check(*args)` about once a second until it passes or `within` wall seconds pass.

    The board and local server keep running between attempts (output is drained), so a
    condition change still waiting in the firmware's journal has time to reach events.db.
    """
    end = time.monotonic() + within
    while True:
        try:
            check(*args)
            return
        except StepFailure as exc:
            if time.monotonic() >= end:
                raise StepFailure(label, f"{exc.expected} (still failing after {within:g} s)", stream=exc.stream) from None
        driver.sleep(min(1.0, max(0.0, end - time.monotonic())), deadline, label)


def _gpx_trackpoint_times(gpx_path: Path) -> list[datetime]:
    root = ET.fromstring(gpx_path.read_bytes())
    times: list[datetime] = []
    for elem in root.iter():
        if elem.tag.rsplit("}", 1)[-1] != "trkpt":
            continue
        for child in elem:
            if child.tag.rsplit("}", 1)[-1] == "time" and child.text and child.text.strip():
                raw = child.text.strip().replace("Z", "+00:00")
                dt = datetime.fromisoformat(raw)
                times.append(dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc))
                break
    return times


def check_trips(state_dir: Path, step: dict[str, object], label: str, *,
                captured_utc: dict[str, datetime] | None = None) -> None:
    data_dir, pairs = state_dir / "data", []
    if data_dir.is_dir():
        for month in sorted(p for p in data_dir.iterdir() if p.is_dir() and MONTH_RE.fullmatch(p.name)):
            for gpx in sorted(month.glob("*.gpx")):
                summary_path = gpx.with_suffix(".json")
                if not summary_path.is_file():
                    raise StepFailure(label, f"GPX file missing JSON summary: {gpx.name}")
                try:
                    summary = json.loads(summary_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise StepFailure(label, f"invalid JSON summary {summary_path.name}: {exc}") from None
                dist = summary.get("distance_miles") if isinstance(summary, dict) else None
                if isinstance(dist, bool) or not isinstance(dist, (int, float)) or not math.isfinite(dist):
                    raise StepFailure(label, f"{gpx.name}: invalid distance_miles={dist!r}")
                pairs.append((gpx, gpx.stat().st_size, float(dist), summary))
    pairs.sort(key=lambda item: (str(item[3].get("start_time") or ""), item[0].name))
    if "count" in step and len(pairs) != step["count"]:
        raise StepFailure(label, f"expected {step['count']} stored trip pair(s), found {len(pairs)}")
    if "min_count" in step and len(pairs) < step["min_count"]:
        raise StepFailure(label, f"expected at least {step['min_count']} stored trip pair(s), found {len(pairs)}")
    for gpx, size, _, _ in pairs:
        if "max_gpx_bytes" in step and size > step["max_gpx_bytes"]:
            raise StepFailure(label, f"{gpx.name} size {size} B exceeds max {step['max_gpx_bytes']} B")
    dists = [d for _, _, d, _ in pairs]
    if "min_distance_miles" in step and (not dists or any(d < step["min_distance_miles"] for d in dists)):
        raise StepFailure(label, f"each trip distance_miles >= {step['min_distance_miles']} (found {dists})")
    if "max_distance_miles" in step and (not dists or any(d > step["max_distance_miles"] for d in dists)):
        raise StepFailure(label, f"each trip distance_miles <= {step['max_distance_miles']} (found {dists})")
    if "min_total_distance_miles" in step and sum(dists) < step["min_total_distance_miles"]:
        raise StepFailure(label, f"total distance_miles >= {step['min_total_distance_miles']} (found {sum(dists):.3f})")
    if "month_folders" in step:
        got_folders = sorted({gpx.parent.name for gpx, _, _, _ in pairs})
        if got_folders != step["month_folders"]:
            raise StepFailure(label, f"expected month_folders {step['month_folders']}, found {got_folders}")
    if "duration_seconds" in step:
        lo, hi = step["duration_seconds"]
        if "trip_index" in step:
            trip_idx = int(step["trip_index"])
            if not 0 <= trip_idx < len(pairs):
                raise StepFailure(label, f"trip_index {trip_idx} out of range (found {len(pairs)} trip(s))")
            dur_targets = [pairs[trip_idx]]
        else:
            if not pairs:
                raise StepFailure(label, "expected stored trip(s) for duration_seconds check, found none")
            dur_targets = pairs
        for gpx, _, _, summary in dur_targets:
            dur = summary.get("duration_seconds")
            if isinstance(dur, bool) or not isinstance(dur, (int, float)) or not math.isfinite(dur) or not (lo <= dur <= hi):
                raise StepFailure(label, f"{gpx.name} duration_seconds {dur!r} outside [{lo:g}, {hi:g}]")
    if "crosses_utc" in step:
        if not pairs:
            raise StepFailure(label, f"expected stored trip crossing {step['crosses_utc']}, found none")
        cut_str = str(step["crosses_utc"])
        cut = datetime.fromisoformat(cut_str[:-1] + "+00:00")
        for gpx, _, _, _ in pairs:
            try:
                times = _gpx_trackpoint_times(gpx)
            except (OSError, ET.ParseError, ValueError) as exc:
                raise StepFailure(label, f"cannot parse GPX times in {gpx.name}: {exc}") from None
            if not times or not (min(times) < cut < max(times)):
                span = f"{min(times).isoformat()}..{max(times).isoformat()}" if times else "no timed trackpoints"
                raise StepFailure(label, f"{gpx.name} GPX times do not cross {cut_str} ({span})")
    if "crosses_ref" in step:
        ref_name = str(step["crosses_ref"])
        ref_dt = (captured_utc or {}).get(ref_name)
        if ref_dt is None:
            raise StepFailure(label, f"captured UTC reference {ref_name!r} is missing")
        trip_idx = int(step.get("trip_index", 0))
        if trip_idx >= len(pairs):
            raise StepFailure(label, f"trip_index {trip_idx} out of range (found {len(pairs)} trip(s))")
        gpx = pairs[trip_idx][0]
        try:
            times = _gpx_trackpoint_times(gpx)
        except (OSError, ET.ParseError, ValueError) as exc:
            raise StepFailure(label, f"cannot parse GPX times in {gpx.name}: {exc}") from None
        if not times or not (min(times) < ref_dt < max(times)):
            span = f"{min(times).isoformat()}..{max(times).isoformat()}" if times else "no timed trackpoints"
            raise StepFailure(label, f"{gpx.name} GPX times do not cross {ref_name}={ref_dt.isoformat()} ({span})")
    if "max_point_gap_seconds" in step:
        limit = float(step["max_point_gap_seconds"])
        if "trip_index" in step:
            trip_idx = int(step["trip_index"])
            if trip_idx >= len(pairs):
                raise StepFailure(label, f"trip_index {trip_idx} out of range (found {len(pairs)} trip(s))")
            targets = [pairs[trip_idx][0]]
        else:
            if not pairs:
                raise StepFailure(label, "expected stored trip(s) for max_point_gap_seconds check, found none")
            targets = [p[0] for p in pairs]
        for gpx in targets:
            try:
                times = _gpx_trackpoint_times(gpx)
            except (OSError, ET.ParseError, ValueError) as exc:
                raise StepFailure(label, f"cannot parse GPX times in {gpx.name}: {exc}") from None
            if len(times) < 2:
                raise StepFailure(label, f"{gpx.name} has fewer than 2 timed trackpoints (found {len(times)})")
            if any(t2 <= t1 for t1, t2 in zip(times[:-1], times[1:], strict=True)):
                raise StepFailure(label, f"{gpx.name} trackpoint times must be strictly increasing")
            worst_gap, (a, b) = max(
                (((t2 - t1).total_seconds(), (t1, t2)) for t1, t2 in zip(times[:-1], times[1:], strict=True)),
                key=lambda item: item[0],
            )
            if worst_gap > limit:
                raise StepFailure(label, f"{gpx.name} trackpoint gap {worst_gap:.2f}s exceeds max {limit:g}s "
                                         f"({a.isoformat()} -> {b.isoformat()})")
    if "end_ref" in step:
        ref_name = str(step["end_ref"])
        ref_dt = (captured_utc or {}).get(ref_name)
        if ref_dt is None:
            raise StepFailure(label, f"captured UTC reference {ref_name!r} is missing")
        trip_idx = int(step.get("trip_index", 0))
        if trip_idx >= len(pairs):
            raise StepFailure(label, f"trip_index {trip_idx} out of range (found {len(pairs)} trip(s))")
        gpx, _, _, summary = pairs[trip_idx]
        end_raw = summary.get("end_time")
        if not isinstance(end_raw, str) or not end_raw.strip():
            raise StepFailure(label, f"{gpx.name} summary missing end_time (got {end_raw!r})")
        try:
            end_dt = _parse_iso_utc(end_raw)
        except ValueError as exc:
            raise StepFailure(label, f"{gpx.name} invalid summary end_time {end_raw!r}: {exc}") from None
        lag = (ref_dt - end_dt).total_seconds()
        max_lag = float(step.get("end_max_lag_seconds", 5.0))
        max_lead = float(step.get("end_max_lead_seconds", 1.0))
        if not (-max_lead <= lag <= max_lag):
            raise StepFailure(label, f"{gpx.name} end_time={end_raw} differs from {ref_name}={ref_dt.isoformat()} "
                                     f"by {lag:+.2f}s (allowed -{max_lead:.1f}s..+{max_lag:.1f}s)")


def check_viewer(state_dir: Path, step: dict[str, object], label: str, *,
                 tracker_dir: Path | None = None, server_python: Path | None = None) -> None:
    run_json = state_dir / "run.json"
    display_tz = "UTC"
    if run_json.is_file():
        try:
            display_tz = viewer_sim.validate_display_tz(
                json.loads(run_json.read_text(encoding="utf-8")).get("display_tz", "UTC")
            )
        except (OSError, ValueError) as exc:
            raise StepFailure(label, f"cannot read display_tz from {run_json}: {exc}") from None
    resolved_tracker = (
        tracker_dir if tracker_dir is not None
        else Path(os.environ.get("TRACKER_DIR", ROOT.parent / "esp32-gps-mileage-tracker"))
    ).expanduser().resolve()
    resolved_python = Path(os.path.abspath((
        server_python if server_python is not None
        else Path(os.environ.get("SERVER_PYTHON", Path.home() / "venv-mileage/bin/python"))
    ).expanduser()))
    years = sorted(step["year_miles"])
    try:
        report = viewer_sim.run_viewer_query(state_dir, resolved_tracker, resolved_python, years, display_tz)
        viewer_sim.evaluate_viewer_report(report, step)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise StepFailure(label, str(exc)) from None


def check_sd(state_dir: Path, step: dict[str, object], label: str) -> None:
    sd_path = state_dir / "sd.img"
    if not sd_path.is_file():
        raise StepFailure(label, f"SD image missing at {sd_path}")
    reader = Fat32Reader(str(sd_path))
    try:
        files = [full for full, is_dir, _c, _s in reader.walk() if not is_dir]
        for pat in step.get("present", ()):
            if not any(fnmatch.fnmatchcase(f.lower(), pat.lower()) for f in files):
                raise StepFailure(label, f"SD file matching {pat!r} present (files: {files})")
        for pat in step.get("absent", ()):
            if matches := [f for f in files if fnmatch.fnmatchcase(f.lower(), pat.lower())]:
                raise StepFailure(label, f"no SD file matching {pat!r} (found: {matches})")
        if "file" in step:
            target = str(step["file"])
            try:
                content = reader.read_path(target).decode("utf-8", errors="replace")
            except FileNotFoundError:
                raise StepFailure(label, f"SD file {target!r} not found (files: {files})") from None
            if "contains" in step and str(step["contains"]) not in content:
                raise StepFailure(label, f"SD file {target!r} contains {step['contains']!r}")
            if "regex" in step and not step["regex"].search(content):
                raise StepFailure(label, f"SD file {target!r} matches /{step['regex'].pattern}/")
    finally:
        reader.close()


def check_oled(state_dir: Path, step: dict[str, object], label: str) -> None:
    path = state_dir / "oled.txt"
    exists = path.is_file()
    if "exists" in step and exists != step["exists"]:
        raise StepFailure(label, f"oled.txt exists={step['exists']} (found {exists})")
    if not any(k in step for k in ("blank", "contains", "not_contains", "regex")):
        return
    if not exists:
        raise StepFailure(label, f"oled.txt missing at {path}")
    text = path.read_text(encoding="utf-8", errors="replace")
    if "blank" in step and (not any(ch in OLED_LIT for ch in text)) != step["blank"]:
        raise StepFailure(label, f"oled.txt blank={step['blank']}")
    if "contains" in step and str(step["contains"]) not in text:
        raise StepFailure(label, f"oled.txt contains {step['contains']!r}")
    if "not_contains" in step and str(step["not_contains"]) in text:
        raise StepFailure(label, f"oled.txt does not contain {step['not_contains']!r}")
    if "regex" in step and not step["regex"].search(text):
        raise StepFailure(label, f"oled.txt matches /{step['regex'].pattern}/")


def check_forbid(lines: list[str], patterns: list[re.Pattern[str]], stream: str, label: str) -> None:
    for pat in patterns:
        for line in lines:
            if pat.search(line):
                raise StepFailure(label, f"forbidden {stream} /{pat.pattern}/ matched: {line}", stream=stream)


class RunnerDriver:
    def __init__(self, command: list[str], cwd: Path, *,
                 quit_timeout: float = 20.0, sigint_timeout: float = 15.0, sigterm_timeout: float = 10.0,
                 interrupted: threading.Event | None = None):
        self.command, self.cwd = list(command), cwd
        self.quit_timeout, self.sigint_timeout, self.sigterm_timeout = quit_timeout, sigint_timeout, sigterm_timeout
        self.interrupted = interrupted  # set by another thread to end this run early
        self.proc: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None
        self._queue: queue.Queue[tuple[str | None, str] | None] = queue.Queue()
        self.events: list[tuple[str, str]] = []
        self.by_stream: dict[str, list[str]] = {s: [] for s in STREAMS}
        self.untagged: list[str] = []
        self.cursor, self.ready, self.eof, self._quit_sent = 0, False, False, False
        self.wait_start = 0  # where the latest wait began looking, for `with_previous`

    def start(self) -> None:
        extra = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        self.proc = subprocess.Popen(
            self.command, cwd=str(self.cwd), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1, **extra,
        )
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            for raw in self.proc.stdout:
                line = raw.rstrip("\r\n")
                m = TAGGED_RE.match(line)
                self._queue.put((m.group(1), m.group(2)) if (m and m.group(1) in self.by_stream) else (None, line))
        finally:
            self._queue.put(None)

    def _consume(self, item: tuple[str | None, str] | None) -> None:
        if item is None:
            self.eof = True
        elif item[0] is not None:
            self.ready = True
            self.events.append((item[0], item[1]))
            self.by_stream[item[0]].append(item[1])
        else:
            self.untagged.append(item[1])
            if item[1].startswith(("Commands:", "Local ingest ready:")):
                self.ready = True

    def pump(self, timeout: float = 0.0) -> None:
        if self.interrupted is not None and self.interrupted.is_set():
            raise StepFailure("interrupted", "the run to finish")
        if timeout > 0 and not self.eof:
            try:
                self._consume(self._queue.get(timeout=timeout))
            except queue.Empty:
                return
        while True:
            try:
                self._consume(self._queue.get_nowait())
            except queue.Empty:
                break

    def _exited(self) -> bool:
        return self.eof or (self.proc is not None and self.proc.poll() is not None)

    def wait_ready(self, timeout: float, label: str = "startup") -> None:
        deadline = time.monotonic() + timeout
        while not self.ready:
            self.pump(timeout=min(0.1, max(0.01, deadline - time.monotonic())))
            if self.ready:
                return
            if self._exited():
                self.drain_after_exit()
                raise StepFailure(label, f"runner exited before ready (code {self.proc.returncode})", stream="runner")
            if time.monotonic() >= deadline:
                raise StepFailure(label, f"runner did not become ready within {timeout:.0f}s", stream="runner")

    def send_command(self, cmd: str, expect: str, match_re: re.Pattern[str] | None,
                     timeout: float, deadline: float, label: str, *, is_quit: bool = False) -> str:
        assert self.proc is not None and self.proc.stdin is not None
        if self.proc.poll() is not None:
            raise StepFailure(label, f"runner exited before {cmd!r} (code {self.proc.returncode})", stream="control")
        self.pump()
        idx = len(self.events)
        self.cursor = max(self.cursor, idx)
        try:
            self.proc.stdin.write(cmd + "\n")
            self.proc.stdin.flush()
        except OSError as exc:
            raise StepFailure(label, f"failed to write {cmd!r}: {exc}", stream="control") from None
        self._quit_sent = self._quit_sent or is_quit
        step_deadline = min(time.monotonic() + timeout, deadline)
        while True:
            self.pump()
            while idx < len(self.events):
                stream, text = self.events[idx]
                idx += 1
                if stream == "control":
                    if expect != "any" and not text.startswith(expect):
                        raise StepFailure(label, f"control reply starting with {expect!r}, got {text!r}", stream="control")
                    if match_re and not match_re.search(text):
                        raise StepFailure(label, f"control reply matching /{match_re.pattern}/, got {text!r}", stream="control")
                    if is_quit:
                        self._wait_proc(self.quit_timeout)
                        self.drain_after_exit()
                        if self.proc.poll() != 0:
                            raise StepFailure(label, f"clean exit (code 0) after quit, got {self.proc.returncode}", stream="runner")
                    return text
            if self._exited():
                self.drain_after_exit()
                raise StepFailure(label, f"runner exited before control reply to {cmd!r} (code {self.proc.returncode})", stream="control")
            if (rem := step_deadline - time.monotonic()) <= 0:
                raise StepFailure(label, f"control reply to {cmd!r} within {timeout:.1f}s", stream="control")
            self.pump(timeout=min(0.1, rem))

    def wait_pattern(self, stream: str, pattern: re.Pattern[str], count: int,
                     timeout: float, deadline: float, label: str, *, with_previous: bool = False) -> list[str]:
        if not with_previous:
            self.wait_start = self.cursor
        step_deadline, matches, idx = min(time.monotonic() + timeout, deadline), [], self.wait_start
        while True:
            self.pump()
            while idx < len(self.events):
                ev_stream, text = self.events[idx]
                idx += 1
                if ev_stream == stream and pattern.search(text):
                    matches.append(text)
                    self.cursor = max(self.cursor, idx)
                    if len(matches) >= count:
                        return matches
            if self._exited():
                self.drain_after_exit()
                raise StepFailure(label, f"{count} match(es) for /{pattern.pattern}/ on {stream} (got {len(matches)}; runner exited {self.proc.returncode})", stream=stream)
            if (rem := step_deadline - time.monotonic()) <= 0:
                raise StepFailure(label, f"{count} match(es) for /{pattern.pattern}/ on {stream} within {timeout:.1f}s (got {len(matches)})", stream=stream)
            self.pump(timeout=min(0.1, rem))

    def sleep(self, seconds: float, deadline: float, label: str) -> None:
        end = min(time.monotonic() + seconds, deadline)
        while (rem := end - time.monotonic()) > 0:
            self.pump(timeout=min(0.1, rem))
            if not self._quit_sent and self._exited():
                self.drain_after_exit()
                raise StepFailure(label, f"runner exited during sleep (code {self.proc.returncode})", stream="serial")
        self.pump()
        if time.monotonic() > deadline + 0.05:
            raise StepFailure(label, "scenario wall timeout exceeded during sleep", stream="serial")

    def drain_after_exit(self) -> None:
        if self._reader:
            self._reader.join(timeout=2)
        self.pump()
        if self.proc and self.proc.poll() is None and self.eof:
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass

    def tail(self, stream: str | None, limit: int = 12) -> tuple[str, list[str]]:
        if stream and self.by_stream.get(stream):
            return stream, self.by_stream[stream][-limit:]
        return ("serial", self.by_stream["serial"][-limit:]) if self.by_stream["serial"] else ("output", self.untagged[-limit:])

    def _wait_proc(self, timeout: float) -> None:
        assert self.proc is not None
        deadline = time.monotonic() + timeout
        while self.proc.poll() is None and (rem := deadline - time.monotonic()) > 0:
            self.pump(timeout=min(0.1, rem))

    def stop(self) -> None:
        proc = self.proc
        self.interrupted = None  # a clean stop still has to read the output
        if proc is None:
            return
        try:
            if proc.poll() is None and self.ready and proc.stdin and not self._quit_sent:
                try:
                    proc.stdin.write("quit\n")
                    proc.stdin.flush()
                    self._quit_sent = True
                except OSError:
                    pass
                self._wait_proc(self.quit_timeout)
            sig = signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT
            for action, wait_s in ((lambda: proc.send_signal(sig), self.sigint_timeout),
                                   (proc.terminate, self.sigterm_timeout), (proc.kill, 5.0)):
                if proc.poll() is not None:
                    break
                try:
                    action()
                except OSError:
                    pass
                self._wait_proc(wait_s)
        except KeyboardInterrupt:  # still end the runner: the clean-up below waits for its output to close
            self.stop()
            raise
        finally:
            if proc.stdin:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            self.drain_after_exit()
            if proc.stdout:
                try:
                    proc.stdout.close()
                except OSError:
                    pass


def build_runner_command(sc: Scenario, *, root: Path = ROOT, runner_script: Path | None = None,
                         tracker_dir: Path | None = None, server_python: Path | None = None,
                         fresh: bool = True, defines: list[str] | tuple[str, ...] = ()) -> list[str]:
    cmd = [sys.executable, "-u", str(runner_script or (root / "esp-emu/run.py")),
           "--board", sc.board]
    if fresh:
        cmd += ["--fresh", "--yes"]
    cmd += ["--route", str(sc.route)]
    if sc.board_sim:
        cmd.append("--board-sim")
    if sc.fast:
        cmd.append("--fast")
    if not sc.sd:
        cmd.append("--no-sd")
    if fresh and sc.sd_free_kib is not None:
        cmd += ["--sd-free-kib", str(sc.sd_free_kib)]
    if sc.gdb_wifi:
        cmd.append("--gdb-wifi")
    if fresh and sc.start_utc:
        cmd += ["--start-utc", sc.start_utc]
    if fresh and sc.display_tz:
        cmd += ["--display-tz", sc.display_tz]
    if sc.gps_seed:
        cmd += ["--gps-seed", str(sc.gps_seed)]
    if sc.gps_fix_seconds is not None:
        cmd += ["--gps-fix-seconds", str(sc.gps_fix_seconds)]
    for define in defines:
        cmd += ["--define", define]
    if tracker_dir is not None:
        cmd += ["--tracker-dir", str(tracker_dir)]
    if server_python is not None:
        cmd += ["--server-python", str(server_python)]
    return cmd


def build_slots() -> int:
    """How many firmware builds may run at once. One keeps several CPU threads busy."""
    return max(1, (os.cpu_count() or 1) // 8)


@contextmanager
def build_slot(slots: threading.Semaphore, interrupted: threading.Event):
    """Hold a build slot, so parallel scenarios don't all compile at once."""
    while not slots.acquire(timeout=0.2):
        if interrupted.is_set():
            raise StepFailure("interrupted", "a free build slot")
    try:
        if interrupted.is_set():  # the slot came free because its build was stopped
            raise StepFailure("interrupted", "a free build slot")
        yield
    finally:
        slots.release()


def launch(driver, build_timeout: float, label: str = "startup") -> None:
    """Build and start a runner. Called with a build slot held, so a failed start is stopped before the slot is free."""
    try:
        driver.start()
        driver.wait_ready(build_timeout, label)
    except BaseException:
        driver.stop()
        raise


def run_scenario(sc: Scenario, *, root: Path = ROOT, runner_script: Path | None = None,
                 tracker_dir: Path | None = None, server_python: Path | None = None,
                 driver_factory=RunnerDriver, slot=nullcontext) -> RunResult:
    """Run one scenario. `slot` returns a context manager held while a runner builds and starts."""
    state_dir = root / "state" / sc.board
    cmd = build_runner_command(sc, root=root, runner_script=runner_script, tracker_dir=tracker_dir,
                               server_python=server_python, fresh=True, defines=sc.defines)
    driver, started, failure = driver_factory(cmd, root), time.monotonic(), None
    prior_streams: dict[str, list[str]] = {s: [] for s in STREAMS}
    captured_utc: dict[str, datetime] = {}
    checkers = {
        "events": check_events,
        "trips": lambda st, sp, lbl: check_trips(st, sp, lbl, captured_utc=captured_utc),
        "sd": check_sd,
        "oled": check_oled,
        "viewer": lambda st, sp, lbl: check_viewer(st, sp, lbl, tracker_dir=tracker_dir, server_python=server_python),
    }
    try:
        with slot():
            started = time.monotonic()  # leave waits for other builds out of the elapsed time
            launch(driver, sc.build_timeout)
        deadline = time.monotonic() + sc.timeout
        for idx, step in enumerate(sc.steps, 1):
            action = step["action"]
            label = (f"step {idx}: do {step['do']!r}" if action == "do" else
                     f"step {idx}: wait {step['stream']} /{step['pattern'].pattern}/" if action == "wait" else
                     f"step {idx}: sleep {step['sleep']}s" if action == "sleep" else
                     (f"step {idx}: restart ({', '.join(step['defines'])})" if step["defines"] else f"step {idx}: restart")
                     if action == "restart" else f"step {idx}: check {step['check']}")
            if action == "do":
                reply = driver.send_command(str(step["do"]), str(step["expect"]), step["match"],
                                            float(step["timeout"]), deadline, label, is_quit=bool(step["is_quit"]))
                if step.get("capture_utc"):
                    found_ts = ISO_UTC_RE.search(reply)
                    if not found_ts:
                        raise StepFailure(label, f"no ISO-8601 UTC timestamp in control reply: {reply!r}", stream="control")
                    captured_utc[str(step["capture_utc"])] = _parse_iso_utc(found_ts.group(0))
            elif action == "wait":
                matches = driver.wait_pattern(str(step["stream"]), step["pattern"], int(step["count"]),
                                              float(step["timeout"]), deadline, label,
                                              with_previous=bool(step["with_previous"]))
                if step.get("capture_utc"):
                    found_ts = ISO_UTC_RE.search(matches[-1])
                    if not found_ts:
                        raise StepFailure(label, f"no ISO-8601 UTC timestamp in matched line: {matches[-1]!r}",
                                          stream=str(step["stream"]))
                    captured_utc[str(step["capture_utc"])] = _parse_iso_utc(found_ts.group(0))
            elif action == "sleep":
                driver.sleep(float(step["sleep"]), deadline, label)
            elif action == "restart":
                if sc.forbid_serial:
                    driver.pump()
                    check_forbid(driver.by_stream["serial"], sc.forbid_serial, "serial", "forbid_serial")
                driver.stop()
                for stream_name in STREAMS:
                    prior_streams[stream_name].extend(driver.by_stream[stream_name])
                restart_cmd = build_runner_command(
                    sc, root=root, runner_script=runner_script, tracker_dir=tracker_dir,
                    server_python=server_python, fresh=False, defines=step["defines"],
                )
                driver = driver_factory(restart_cmd, root)
                wait_started = time.monotonic()
                with slot():
                    started += time.monotonic() - wait_started
                    launch(driver, sc.build_timeout, label)
                deadline += time.monotonic() - wait_started
            elif step["check"] == "forbid":
                driver.pump()
                stream_name = str(step["stream"])
                check_forbid(prior_streams[stream_name] + driver.by_stream[stream_name],
                             step["patterns"], stream_name, label)
            elif "within" in step:
                poll_check(checkers[str(step["check"])], (state_dir, step, label), driver,
                           float(step["within"]), deadline, label)
            else:
                checkers[str(step["check"])](state_dir, step, label)
        if sc.forbid_serial:
            driver.pump()
            check_forbid(driver.by_stream["serial"], sc.forbid_serial, "serial", "forbid_serial")
    except StepFailure as exc:
        failure = exc
    finally:
        driver.stop()

    elapsed, log_path = time.monotonic() - started, latest_run_log(state_dir)
    if failure is not None:
        tail_stream, tail = driver.tail(failure.stream)
        build_error, build_log = build_failure(getattr(driver, "untagged", []))
        return RunResult(sc, "KNOWN-FAIL" if sc.known_failure else "FAIL", elapsed,
                         failure=failure, tail=tail, tail_stream=tail_stream, log_path=log_path,
                         build_error=build_error, build_log=build_log)
    return RunResult(sc, "PASS", elapsed, log_path=log_path)


def format_result(result: RunResult) -> str:
    note = (f" -- {result.scenario.known_failure}" if result.status == "KNOWN-FAIL" else
            f" -- known_failure resolved: {result.scenario.known_failure}" if result.scenario.known_failure else "")
    lines = [f"{result.status:<10} {result.scenario.name} ({result.elapsed:.1f}s){note}"]
    if result.failure is not None:
        lines += [f"  failing step: {result.failure.step_label}", f"  expected:     {result.failure.expected}"]
        if result.build_error:
            lines.append(f"  build error:  {result.build_error}")
        if result.build_log:
            lines.append(f"  build log:    {result.build_log}")
        if result.tail:
            lines += [f"  last {result.tail_stream} lines:", *(f"    {item}" for item in result.tail)]
        if result.log_path:
            lines.append(f"  run log:      {result.log_path}")
    return "\n".join(lines)


def run_selected(selected: list[Scenario], jobs: int, **options) -> list[RunResult]:
    """Run the scenarios, up to `jobs` at once, and print each result in the order given."""
    interrupted, slots, results = threading.Event(), threading.Semaphore(build_slots()), []

    def run_one(sc: Scenario) -> RunResult:
        return run_scenario(sc, driver_factory=lambda cmd, cwd: RunnerDriver(cmd, cwd, interrupted=interrupted),
                            slot=lambda: build_slot(slots, interrupted), **options)

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        try:
            for future in [pool.submit(run_one, sc) for sc in selected]:
                results.append(future.result())
                print(format_result(results[-1]), flush=True)
        except BaseException:
            # Leaving the `with` block waits for every running scenario to stop its own runner.
            interrupted.set()
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    return results


def format_summary(results: list[RunResult]) -> str:
    counts = Counter(r.status for r in results)
    lines = [f"Summary: {len(results)} run, " +
             ", ".join(f"{counts[status]} {status}" for status in ("PASS", "FAIL", "KNOWN-FAIL"))]
    return "\n".join(lines + [f"  FAIL {r.scenario.name}" for r in results if r.status == "FAIL"])


def install_signal_handlers() -> None:
    signal.signal(signal.SIGINT, signal.default_int_handler)
    numbers = [getattr(signal, n) for n in ("SIGTERM", "SIGHUP") if hasattr(signal, n)]

    def handle(_signum, _frame):
        for num in numbers:
            signal.signal(num, signal.SIG_IGN)
        raise KeyboardInterrupt

    for num in numbers:
        signal.signal(num, handle)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenarios", nargs="*", type=Path, help="Scenario TOML file(s) to run")
    parser.add_argument("--all", action="store_true", help="Run all non-slow scenarios in scenarios/")
    parser.add_argument("--slow", action="store_true", help="Include slow scenarios with --all")
    parser.add_argument("--scenarios-dir", type=Path, default=ROOT / "scenarios")
    parser.add_argument("--tracker-dir", type=Path, default=None)
    parser.add_argument("--server-python", type=Path, default=None, help="Override path to server venv Python")
    parser.add_argument("--runner", type=Path, default=None, help="Override path to esp-emu/run.py")
    parser.add_argument("--gps-seed", type=int, default=None, metavar="N",
                        help="Run with this GPS noise seed instead of each scenario's own")
    parser.add_argument("--jobs", type=int, default=1, metavar="N",
                        help="Run up to N scenarios at once (default: 1)")
    parser.add_argument("--validate-only", action="store_true", help="Validate scenario files without running")
    args = parser.parse_args(argv)
    try:
        if args.gps_seed is not None:
            _gps_seed(args.gps_seed, "--gps-seed")
        selected = select_scenarios(args.scenarios, run_all=args.all, include_slow=args.slow,
                                    scenarios_dir=args.scenarios_dir, root=ROOT)
        if args.jobs < 1:
            raise ValidationError("--jobs must be 1 or more")
        repeated = [name for name, n in Counter(sc.name for sc in selected).items() if n > 1]
        if args.jobs > 1 and repeated:
            raise ValidationError(f"--jobs needs different scenarios; {', '.join(repeated)} would share a board")
    except ValidationError as exc:
        print(f"Scenario error: {exc}", file=sys.stderr)
        return 2
    if args.gps_seed is not None:
        for sc in selected:
            sc.gps_seed = args.gps_seed
    if args.validate_only:
        for sc in selected:
            print(f"VALID      {sc.name} ({len(sc.steps)} steps)")
        return 0
    install_signal_handlers()
    results = run_selected(selected, args.jobs, root=ROOT, runner_script=args.runner,
                           tracker_dir=args.tracker_dir, server_python=args.server_python)
    if len(results) > 1:
        print(format_summary(results), flush=True)
    return 1 if any(r.status == "FAIL" for r in results) else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Scenario run interrupted.", file=sys.stderr)
        raise SystemExit(130) from None
