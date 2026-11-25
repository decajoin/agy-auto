#!/usr/bin/env python3
"""Custom status line script for Antigravity CLI (agy).

Displays:
- Active profile badge (e.g. [acc1], [acc2]) when AGY_PROFILE is set
- Active model name
- Current permission / execution mode badge (e.g. [ASK], [EDIT], [AUTO], [PLAN], [BYPASS])
- Context window progress bar & token usage
- 5-hour (5h) and 7-day (weekly) quota progress bars with reset countdown

Uses pure ASCII symbols (no ambiguous-width Unicode glyphs) to prevent
character/number overlap across terminal fonts and CJK locales.
"""

import json
import os
from pathlib import Path
import sys
from typing import Any, Optional

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
MAGENTA = "\033[35m"


def fmt_tokens(n: float) -> str:
    n = max(0.0, float(n))
    if n >= 1_000_000:
        val = n / 1_000_000
        return f"{val:.1f}M" if val < 10 else f"{val:.0f}M"
    if n >= 1_000:
        val = n / 1_000
        return f"{val:.1f}k" if val < 100 else f"{val:.0f}k"
    return str(int(round(n)))


def fmt_duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return ""
    s = max(0, int(seconds))
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}d{hours}h"
    if hours > 0:
        return f"{hours}h{mins:02d}m"
    return f"{mins}m"


def render_bar(pct: float, width: int = 8) -> str:
    clamped = max(0.0, min(100.0, pct))
    filled = int(round(clamped / 100.0 * width))
    empty = width - filled
    if clamped >= 85:
        color = RED
    elif clamped >= 60:
        color = YELLOW
    else:
        color = GREEN
    bar = f"{DIM}[{RESET}{color}{'#' * filled}{RESET}{DIM}{'-' * empty}]{RESET}"
    return f"{bar} {color}{clamped:.0f}%{RESET}"


def extract_window_info(window: Any) -> tuple[Optional[float], Optional[float]]:
    if not isinstance(window, dict):
        return None, None
    used_pct: Optional[float] = None
    if window.get("used_percentage") is not None:
        used_pct = float(window["used_percentage"])
    elif window.get("used_fraction") is not None:
        used_pct = float(window["used_fraction"]) * 100.0
    elif window.get("remaining_percentage") is not None:
        used_pct = 100.0 - float(window["remaining_percentage"])
    elif window.get("remaining_fraction") is not None:
        used_pct = (1.0 - float(window["remaining_fraction"])) * 100.0
    elif window.get("utilization") is not None:
        val = float(window["utilization"])
        used_pct = val * 100.0 if val <= 1.0 else val

    reset_sec = window.get("reset_in_seconds")
    return used_pct, float(reset_sec) if reset_sec is not None else None


def find_quota_windows(
    data: dict, model_name: str
) -> tuple[tuple[Optional[float], Optional[float]], tuple[Optional[float], Optional[float]]]:
    quota = data.get("quota") or data.get("rate_limits") or {}
    if not isinstance(quota, dict):
        return (None, None), (None, None)

    is_gemini = "gemini" in model_name.lower()
    if is_gemini:
        five_keys = ("gemini-5h", "five_hour", "5h", "3p-5h")
        week_keys = ("gemini-weekly", "seven_day", "weekly", "7d", "3p-weekly")
    else:
        five_keys = ("3p-5h", "five_hour", "5h", "gemini-5h")
        week_keys = ("3p-weekly", "seven_day", "weekly", "7d", "gemini-weekly")

    five_info: tuple[Optional[float], Optional[float]] = (None, None)
    for k in five_keys:
        if k in quota:
            info = extract_window_info(quota[k])
            if info[0] is not None:
                five_info = info
                break

    week_info: tuple[Optional[float], Optional[float]] = (None, None)
    for k in week_keys:
        if k in quota:
            info = extract_window_info(quota[k])
            if info[0] is not None:
                week_info = info
                break

    return five_info, week_info


def _detect_parent_skip_permissions() -> bool:
    try:
        pid = os.getppid()
        for _ in range(5):
            if pid <= 1:
                break
            cmdline_path = Path(f"/proc/{pid}/cmdline")
            if cmdline_path.is_file():
                args = cmdline_path.read_bytes().split(b"\x00")
                if b"--dangerously-skip-permissions" in args:
                    return True
            stat_path = Path(f"/proc/{pid}/stat")
            if not stat_path.is_file():
                break
            stat_text = stat_path.read_text(encoding="utf-8", errors="ignore")
            rparen = stat_text.rfind(")")
            if rparen == -1:
                break
            fields = stat_text[rparen + 2 :].split()
            pid = int(fields[1]) if len(fields) > 1 else 0
    except Exception:
        pass
    return False


def _read_settings_tool_permission() -> str:
    try:
        settings_path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
        if settings_path.is_file():
            cfg = json.loads(settings_path.read_text(encoding="utf-8"))
            val = cfg.get("toolPermission")
            if isinstance(val, str):
                return val.strip().lower()
    except Exception:
        pass
    return ""


def render_permission_badge(data: dict) -> str:
    sandbox_obj = data.get("sandbox")
    sandbox_on = isinstance(sandbox_obj, dict) and bool(sandbox_obj.get("enabled"))

    if data.get("permission_mode") == "bypass" or _detect_parent_skip_permissions():
        label = "BYPASS+SBX" if sandbox_on else "BYPASS"
        return f"{RED}{BOLD}[{label}]{RESET}"

    cycle_mode = str(data.get("cycle_mode") or "").strip().lower()
    tool_perm = _read_settings_tool_permission()

    if cycle_mode == "auto":
        label, color = "AUTO", GREEN
    elif cycle_mode == "accept-edits":
        label, color = "EDIT", YELLOW
    elif cycle_mode == "plan":
        label, color = "PLAN", MAGENTA
    elif tool_perm == "always-proceed":
        label, color = "ALLOW-ALL", RED
    elif tool_perm == "proceed-in-sandbox":
        label, color = "SBX-AUTO", GREEN
    elif tool_perm == "strict":
        label, color = "STRICT", MAGENTA
    else:
        label, color = "ASK", YELLOW

    if cycle_mode in ("accept-edits", "plan") and tool_perm == "always-proceed":
        label = f"{label}/ALL"

    if sandbox_on and "SBX" not in label:
        label = f"{label}+SBX"

    return f"{color}[{label}]{RESET}"


def main() -> None:
    try:
        raw = sys.stdin.read().strip()
        data = json.loads(raw) if raw else {}
    except Exception:
        data = {}

    model_obj = data.get("model")
    if isinstance(model_obj, dict):
        model_name = (
            model_obj.get("display_name")
            or model_obj.get("name")
            or model_obj.get("id")
            or "Unknown"
        )
    elif isinstance(model_obj, str) and model_obj:
        model_name = model_obj
    else:
        model_name = "Unknown"

    cw = data.get("context_window") or {}
    pct = cw.get("used_percentage")
    cw_size = cw.get("context_window_size") or cw.get("total_tokens") or 0

    used_tokens = cw.get("used_tokens")
    if used_tokens is None:
        cur = cw.get("current_usage") or {}
        if isinstance(cur, dict) and cur:
            used_tokens = (
                (cur.get("input_tokens") or 0)
                + (cur.get("cache_creation_input_tokens") or 0)
                + (cur.get("cache_read_input_tokens") or 0)
                + (cur.get("output_tokens") or 0)
            )
    if used_tokens is None and pct is not None and cw_size:
        used_tokens = round(float(pct) * float(cw_size) / 100.0)

    if pct is None:
        pct = (float(used_tokens) / float(cw_size) * 100.0) if (cw_size and used_tokens is not None) else 0.0
    else:
        pct = float(pct)

    ctx_segment = f"Ctx {render_bar(pct, width=8)}"

    usage_parts = []
    if cw_size and used_tokens is not None:
        usage_parts.append(f"{fmt_tokens(used_tokens)}/{fmt_tokens(cw_size)}")
    elif used_tokens:
        usage_parts.append(f"{fmt_tokens(used_tokens)} tok")

    total_in = cw.get("total_input_tokens")
    total_out = cw.get("total_output_tokens")
    if total_in is not None or total_out is not None:
        usage_parts.append(f"in:{fmt_tokens(total_in or 0)} out:{fmt_tokens(total_out or 0)}")

    cost = data.get("cost") or {}
    if isinstance(cost, dict) and cost.get("total_cost_usd") is not None:
        usage_parts.append(f"${float(cost['total_cost_usd']):.3f}")

    if usage_parts:
        ctx_segment += f" {MAGENTA}({', '.join(usage_parts)}){RESET}"

    (five_pct, five_reset), (week_pct, week_reset) = find_quota_windows(data, model_name)

    if five_pct is not None:
        rst = fmt_duration(five_reset)
        five_seg = f"5h {render_bar(five_pct, width=6)}" + (f" {DIM}({rst}){RESET}" if rst else "")
    else:
        five_seg = f"{DIM}5h [------] --%{RESET}"

    if week_pct is not None:
        rst = fmt_duration(week_reset)
        week_seg = f"周 {render_bar(week_pct, width=6)}" + (f" {DIM}({rst}){RESET}" if rst else "")
    else:
        week_seg = f"{DIM}周 [------] --%{RESET}"

    perm_seg = render_permission_badge(data)

    segments = []
    profile = os.environ.get("AGY_PROFILE", "").strip()
    if profile:
        segments.append(f"{MAGENTA}{BOLD}[{profile}]{RESET}")
    segments.extend(
        [
            f"{CYAN}{BOLD}{model_name}{RESET}",
            perm_seg,
            ctx_segment,
            five_seg,
            week_seg,
        ]
    )

    sep = f" {DIM}|{RESET} "
    print(sep.join(segments))


if __name__ == "__main__":
    main()
