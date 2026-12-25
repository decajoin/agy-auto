#!/usr/bin/env python3
"""Local Antigravity CLI (agy) multi-account scheduler. Python 3.11+, standard library only."""
import argparse
import concurrent.futures
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid

ROOT = Path(__file__).resolve().parent
PRIME_PROMPT = "Do not use any tools. Reply only OK."

# Map common display names to CLI --model IDs when needed
MODEL_DISPLAY_TO_ID = {
    "Gemini 4 Neon (High)": "gemini-4-neon-high",
    "Gemini 4 Neon (XHigh)": "gemini-4-neon-xhigh",
    "Gemini 4 Neon (Medium)": "gemini-4-neon-medium",
    "Gemini 4 Neon (Low)": "gemini-4-neon-low",
    "Gemini 4 Carbon (High)": "gemini-4-carbon-high",
    "Gemini 4 Carbon (Medium)": "gemini-4-carbon-medium",
    "Gemini 4 Carbon (Low)": "gemini-4-carbon-low",
    "Gemini 4 Argon (High)": "gemini-4-argon-high",
    "Gemini 4 Argon (Medium)": "gemini-4-argon-medium",
    "Gemini 4 Argon (Low)": "gemini-4-argon-low",
    "Gemini 4 Hydrogen (High)": "gemini-4-hydrogen-high",
    "Gemini 4 Hydrogen (XHigh)": "gemini-4-hydrogen-xhigh",
    "Gemini 4 Hydrogen (Medium)": "gemini-4-hydrogen-medium",
    "Gemini 4 Hydrogen (Low)": "gemini-4-hydrogen-low",
    "Gemini 3.8 Flash (High)": "gemini-3.8-flash-high",
    "Gemini 3.8 Flash (Medium)": "gemini-3.8-flash-medium",
    "Gemini 3.8 Flash (Low)": "gemini-3.8-flash-low",
    "Claude Opus 5.5 (High)": "claude-opus-5-5-high",
    "Claude Opus 5.5 (Medium)": "claude-opus-5-5-medium",
    "Claude Opus 5.5 (Low)": "claude-opus-5-5-low",
    "Claude Sonnet 5.5 (High)": "claude-sonnet-5-5-high",
    "Claude Sonnet 5.5 (Medium)": "claude-sonnet-5-5-medium",
    "Claude Sonnet 5.5 (Low)": "claude-sonnet-5-5-low",
    "GPT-OSS 120B (Medium)": "gpt-oss-120b-medium",
}


def resolve_path(raw: str | Path | None, *, base: Path = ROOT) -> str:
    if not raw:
        return ""
    text = os.path.expandvars(os.path.expanduser(str(raw)))
    p = Path(text)
    if not p.is_absolute():
        p = (base / p).resolve()
    return str(p)


def load_settings(path: str | Path) -> dict:
    cfg_path = Path(path)
    if not cfg_path.is_file():
        raise ValueError(
            f"未找到配置文件 {cfg_path}；请先复制 settings.example.json 为 settings.json 并填写账号配置。"
        )
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    return normalize_config(raw, base=cfg_path.resolve().parent)


def normalize_config(raw: dict, *, base: Path = ROOT) -> dict:
    cfg = dict(raw)
    if not isinstance(cfg.get("accounts"), dict) or not cfg["accounts"]:
        raise ValueError("settings.json 必须至少配置一个 accounts 账号。")
    cfg["binary"] = resolve_path(cfg.get("binary", "agy"), base=base) if ("/" in str(cfg.get("binary", "")) or str(cfg.get("binary", "")).startswith("~")) else str(cfg.get("binary", "agy"))
    if cfg.get("profile_launcher"):
        cfg["profile_launcher"] = resolve_path(cfg["profile_launcher"], base=base)
    if cfg.get("probe_cwd"):
        cfg["probe_cwd"] = resolve_path(cfg["probe_cwd"], base=base)
    cfg.setdefault("model", "Gemini 4 Neon (High)")
    cfg.setdefault("prime_group", "gemini")
    cfg.setdefault("prime_models", {"gemini": "gemini-3.8-flash-low", "3p": "claude-sonnet-5-5-low"})
    cfg.setdefault("min_remaining_percent", 5)
    cfg.setdefault("refresh_priority_minutes", 60)
    cfg.setdefault("busy_penalty", 20)
    cfg.setdefault("query_timeout_seconds", 20)

    normalized_accounts = {}
    for name, acct in cfg["accounts"].items():
        if not isinstance(acct, dict) or not acct.get("home"):
            raise ValueError(f"账号 {name} 缺少 home 路径配置。")
        item = dict(acct)
        item["home"] = resolve_path(acct["home"], base=base)
        item.setdefault("weight", 1.0)
        normalized_accounts[name] = item
    cfg["accounts"] = normalized_accounts
    return cfg


def display_account(name: str | None, cfg: dict | None = None) -> str:
    if not name:
        return ""
    if cfg and name in cfg.get("accounts", {}):
        label = cfg["accounts"][name].get("label")
        if label:
            return str(label)
    return name


def resolve_account_name(raw: str | None, cfg: dict) -> str | None:
    if not raw:
        return None
    accounts = cfg.get("accounts", {})
    if raw in accounts:
        return raw
    for name, acct in accounts.items():
        if acct.get("label") == raw:
            return name
        aliases = acct.get("aliases") or []
        if raw in aliases:
            return name
    return raw


def quota_group_for_model(model: str | None, explicit_group: str | None = None) -> str:
    if explicit_group in ("gemini", "3p"):
        return explicit_group
    low = (model or "").strip().lower()
    if any(tok in low for tok in ("claude", "opus", "sonnet", "gpt", "3p")):
        return "3p"
    return "gemini"


def cli_model_arg(model: str | None) -> str | None:
    if not model:
        return None
    return MODEL_DISPLAY_TO_ID.get(model, model)


def fingerprint_from_scope(scope: str) -> str:
    return hashlib.sha256(scope.strip().encode("utf-8")).hexdigest()[:16]


def identity(home: str | Path) -> str:
    """Derive a privacy-safe identity fingerprint without reading OAuth tokens or emails."""
    home_path = Path(home)
    token_path = home_path / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    if not token_path.is_file() or token_path.stat().st_size == 0:
        raise ValueError("未登录 Antigravity（缺少本地凭证）")
    scope_path = home_path / ".config" / "antigravity" / "credential-user-scope"
    if scope_path.is_file():
        scope = scope_path.read_text(encoding="utf-8", errors="ignore").strip()
        if scope:
            return fingerprint_from_scope(scope)
    inst_path = home_path / ".gemini" / "antigravity-cli" / "installation_id"
    seed = inst_path.read_text(encoding="utf-8", errors="ignore").strip() if inst_path.is_file() else str(home_path)
    return fingerprint_from_scope(f"fallback:{seed}")


def parse_iso_timestamp(value: str | None) -> float:
    if not value or not isinstance(value, str):
        return 0.0
    text = value.strip()
    if not text:
        return 0.0
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    ts = parsed.timestamp()
    return 0.0 if ts <= 1.0 else ts


def parse_quota_groups(quota_obj: dict, cfg: dict, now: float | None = None) -> dict[str, dict]:
    """Parse Antigravity statusLine quota dict into normalized gemini and 3p groups."""
    now = time.time() if now is None else now
    min_rem = float(cfg.get("min_remaining_percent", 5))
    group_specs = {
        "gemini": (("gemini-5h", 300), ("gemini-weekly", 10080)),
        "3p": (("3p-5h", 300), ("3p-weekly", 10080)),
    }
    parsed: dict[str, dict] = {}
    for group_name, bucket_defs in group_specs.items():
        windows = []
        disabled = False
        for bucket_key, duration_mins in bucket_defs:
            raw = quota_obj.get(bucket_key)
            if not isinstance(raw, dict):
                continue
            if raw.get("disabled"):
                disabled = True
            frac = raw.get("remaining_fraction")
            if isinstance(frac, (int, float)):
                remaining = round(max(0.0, min(100.0, float(frac) * 100.0)), 2)
            elif isinstance(raw.get("remaining_percentage"), (int, float)):
                remaining = round(max(0.0, min(100.0, float(raw["remaining_percentage"]))), 2)
            elif isinstance(raw.get("used_percentage"), (int, float)):
                remaining = round(max(0.0, min(100.0, 100.0 - float(raw["used_percentage"]))), 2)
            else:
                continue
            resets_at = parse_iso_timestamp(raw.get("reset_time"))
            raw_secs = raw.get("reset_in_seconds")
            if resets_at > 0:
                reset_in_mins = (resets_at - now) / 60.0
                idle = False
            elif isinstance(raw_secs, (int, float)) and raw_secs > 0:
                resets_at = now + float(raw_secs)
                reset_in_mins = float(raw_secs) / 60.0
                idle = False
            else:
                resets_at = 0.0
                reset_in_mins = None
                idle = remaining >= 100.0
            windows.append(
                dict(
                    window="primary" if duration_mins == 300 else "secondary",
                    bucket=bucket_key,
                    remaining=remaining,
                    duration_mins=duration_mins,
                    resets_at=resets_at,
                    reset_in_mins=round(reset_in_mins, 2) if reset_in_mins is not None else None,
                    idle=idle,
                )
            )
        stale = any(
            (not w["idle"]) and w["resets_at"] > 0 and w["reset_in_mins"] is not None and w["reset_in_mins"] < 0
            for w in windows
        )
        eligible = bool(windows) and (not disabled) and (not stale) and all(w["remaining"] > min_rem for w in windows)
        if not windows:
            reason = "缺少额度窗口"
        elif disabled:
            reason = "服务端已禁用该额度组"
        elif stale:
            reason = "额度数据已过期"
        elif not all(w["remaining"] > min_rem for w in windows):
            reason = f"额度不足（≤ {min_rem:g}%）"
        else:
            reason = "可用"
        parsed[group_name] = dict(windows=windows, eligible=eligible, reason=reason)
    return parsed


def _inspect_probe_log_error(log_path: Path) -> str | None:
    """Detect fatal auth/eligibility errors in a probe log without exposing sensitive URLs/emails."""
    try:
        text = log_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    if "not eligible for Antigravity" in text or "not currently available in your location" in text:
        return "账号地区不可用（Eligibility check failed）"
    if "Verify your account to continue" in text:
        return "账号需要安全验证（403 Verify your account）"
    if "Please sign in" in text or ("You are not logged into Antigravity" in text and "authenticated successfully" not in text):
        return "未登录 Antigravity"
    return None


def probe_quota_via_statusline(cfg: dict, home: str) -> dict:
    """Query live quota with zero token usage via documented --settings + statusLine hook."""
    timeout_s = float(cfg.get("query_timeout_seconds", 20))
    tmpdir = Path(tempfile.mkdtemp(prefix="agy_quota_probe_"))
    out_file = tmpdir / "quota.json"
    hook_file = tmpdir / "hook.py"
    log_file = tmpdir / "probe.log"
    hook_file.write_text(
        f"""#!/usr/bin/env python3
import json, os, sys
raw = sys.stdin.read().strip()
if raw:
    try:
        d = json.loads(raw)
    except Exception:
        d = {{}}
    if isinstance(d, dict) and d.get("quota"):
        tmp = {str(out_file)!r} + ".tmp"
        with open(tmp, "w", encoding="utf-8") as out:
            json.dump({{"plan_tier": d.get("plan_tier"), "quota": d.get("quota"), "version": d.get("version")}}, out)
        os.replace(tmp, {str(out_file)!r})
print("ok")
""",
        encoding="utf-8",
    )
    hook_file.chmod(0o755)
    settings_arg = json.dumps({"statusLine": {"type": "command", "command": str(hook_file)}})
    master, slave = pty.openpty()
    env = dict(os.environ, HOME=str(home), TERM="xterm-256color")
    env.pop("XDG_CONFIG_HOME", None)
    configured_cwd = cfg.get("probe_cwd")
    probe_cwd = configured_cwd if (configured_cwd and Path(configured_cwd).is_dir()) else str(home)
    proc = None
    try:
        proc = subprocess.Popen(
            [cfg["binary"], "--settings", settings_arg, "--log-file", str(log_file)],
            cwd=probe_cwd,
            env=env,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            close_fds=True,
            start_new_session=True,
        )
        os.close(slave)
        slave = -1
        t0 = time.monotonic()
        deadline = t0 + timeout_s
        last_log_check = t0 + 2.5
        while time.monotonic() < deadline:
            if out_file.is_file() and out_file.stat().st_size > 0:
                return json.loads(out_file.read_text(encoding="utf-8"))
            now_m = time.monotonic()
            if now_m >= last_log_check:
                last_log_check = now_m + 1.0
                err = _inspect_probe_log_error(log_file)
                if err:
                    raise RuntimeError(err)
            ready, _, _ = select.select([master], [], [], 0.1)
            if ready:
                try:
                    os.read(master, 4096)
                except OSError:
                    break
            if proc.poll() is not None:
                break
        if out_file.is_file() and out_file.stat().st_size > 0:
            return json.loads(out_file.read_text(encoding="utf-8"))
        err = _inspect_probe_log_error(log_file)
        if err:
            raise RuntimeError(err)
        raise TimeoutError(f"查询超时（{timeout_s:g}s）")
    finally:
        if slave >= 0:
            with contextlib.suppress(OSError):
                os.close(slave)
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(Exception):
                    proc.wait(timeout=2)
        with contextlib.suppress(OSError):
            os.close(master)
        shutil.rmtree(tmpdir, ignore_errors=True)


def query_account(name: str, account: dict, cfg: dict, group: str = "gemini", probe_fn=probe_quota_via_statusline) -> dict:
    try:
        fp = identity(account["home"])
        raw = probe_fn(cfg, account["home"])
        groups = parse_quota_groups(raw.get("quota") or {}, cfg)
        active_grp = groups[group]
        return dict(
            account=name,
            display_name=display_account(name, cfg),
            fingerprint=fp,
            ok=True,
            plan=raw.get("plan_tier") or "pro",
            version=raw.get("version"),
            group=group,
            groups=groups,
            windows=active_grp["windows"],
            eligible=active_grp["eligible"],
            reason=active_grp["reason"],
        )
    except Exception as exc:
        msg = str(exc) if isinstance(exc, (RuntimeError, ValueError, TimeoutError)) else type(exc).__name__
        return dict(
            account=name,
            display_name=display_account(name, cfg),
            ok=False,
            eligible=False,
            group=group,
            groups={"gemini": dict(windows=[], eligible=False, reason=msg), "3p": dict(windows=[], eligible=False, reason=msg)},
            windows=[],
            reason="查询失败：" + msg,
        )


def query_all(cfg: dict, group: str = "gemini", probe_fn=probe_quota_via_statusline) -> list[dict]:
    items = list(cfg["accounts"].items())
    if not items:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(items)) as pool:
        futs = [pool.submit(query_account, name, acct, cfg, group, probe_fn) for name, acct in items]
        return [f.result() for f in futs]


def process_key(pid: int) -> str | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
        if stat[0] == "Z":
            return None
        return stat[19]
    except (OSError, IndexError):
        return None


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)

    @contextlib.contextmanager
    def transaction(self):
        with (self.path / "state.lock").open("a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            p = self.path / "state.json"
            data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else dict(sessions={}, active={})
            data.setdefault("sessions", {})
            data.setdefault("active", {})
            data["active"] = {
                k: v
                for k, v in data["active"].items()
                if (process_key(v["pid"]) is not None and process_key(v["pid"]) == v["process_key"])
                or (
                    v.get("child_pid")
                    and process_key(v["child_pid"]) is not None
                    and process_key(v["child_pid"]) == v.get("child_key")
                )
            }
            yield data
            temp = self.path / ("state." + uuid.uuid4().hex + ".tmp")
            temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.chmod(0o600)
            os.replace(temp, p)

    def log(self, event: dict):
        with (self.path / "state.lock").open("a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with (self.path / "events.jsonl").open("a", encoding="utf-8") as out:
                out.write(
                    json.dumps(dict(time=dt.datetime.now().astimezone().isoformat(), **event), ensure_ascii=False) + "\n"
                )


def choose(rows: list[dict], cfg: dict, active: dict, *, group: str = "gemini", preferred=None, exclude=None, forced=None):
    candidates = []
    horizon = float(cfg["refresh_priority_minutes"])
    busy_penalty = float(cfg["busy_penalty"])
    for row in rows:
        grp = (row.get("groups") or {}).get(group) if "groups" in row else None
        windows = grp["windows"] if grp is not None else row.get("windows", [])
        eligible = grp["eligible"] if grp is not None else row.get("eligible", False)
        if not row.get("ok", True) or not eligible or row["account"] == exclude:
            continue
        if forced and row["account"] != forced:
            continue
        headroom = min(w["remaining"] for w in windows)
        urgency = max(
            (
                w["remaining"] * (1.0 - w["reset_in_mins"] / horizon)
                for w in windows
                if w.get("reset_in_mins") is not None and 0 < w["reset_in_mins"] < horizon
            ),
            default=0.0,
        )
        busy = sum(a["account"] == row["account"] for a in active.values())
        weight = float(cfg["accounts"][row["account"]].get("weight", 1.0))
        score = (headroom + urgency) * weight - busy * busy_penalty
        candidates.append(dict(row, windows=windows, group=group, score=round(score, 2), busy=busy, urgency=round(urgency, 2)))
    if not candidates:
        raise ValueError(f"没有可用账号（额度组 {group}）；运行 agy-auto status 查看额度和刷新时间。")
    retained = next((r for r in candidates if r["account"] == preferred), None)
    selected = retained or max(candidates, key=lambda r: r["score"])
    if forced:
        reason = f"手动指定账号，已确认 {group} 额度可用"
    elif retained:
        reason = f"原账号额度充足（{group}），保留会话归属"
    else:
        reason = f"{group} 综合评分 {selected['score']}，刷新优先分 {selected['urgency']}，运行任务 {selected['busy']}"
    return selected, reason


def _format_window(w: dict) -> str:
    label = "5h" if w["duration_mins"] == 300 else "周"
    if w.get("idle"):
        return f"{label} {w['remaining']:g}%（空闲）"
    reset = dt.datetime.fromtimestamp(w["resets_at"]).astimezone().strftime("%m-%d %H:%M") if w.get("resets_at") else "?"
    return f"{label} {w['remaining']:g}%（刷新 {reset}）"


def format_quota_row(row: dict, focus_group: str = "gemini", cfg: dict | None = None, width: int = 6) -> str:
    name = display_account(row["account"], cfg)
    if not row.get("ok"):
        return f"{name:{width}} [{row['reason']}]"
    parts = []
    for grp_name, grp_label in (("gemini", "Gemini"), ("3p", "3P")):
        grp = (row.get("groups") or {}).get(grp_name)
        if not grp or not grp["windows"]:
            continue
        marker = "*" if grp_name == focus_group else " "
        win_text = " / ".join(_format_window(w) for w in grp["windows"])
        parts.append(f"{marker}{grp_label}: {win_text}")
    grp_status = (row.get("groups") or {}).get(focus_group, {}).get("reason", row["reason"])
    return f"{name:{width}} {' ｜ '.join(parts)} [{grp_status}]"


def print_quota_rows(rows: list[dict], file, focus_group: str = "gemini", cfg: dict | None = None):
    width = max((len(display_account(r["account"], cfg)) for r in rows), default=6)
    width = max(width, 6)
    for row in rows:
        print(format_quota_row(row, focus_group=focus_group, cfg=cfg, width=width), file=file)


def _parse_workspace_cwd(workspace_uris: str | None) -> str:
    if not workspace_uris:
        return ""
    try:
        uris = json.loads(workspace_uris)
        if isinstance(uris, list) and uris:
            uri = str(uris[0])
            if uri.startswith("file://"):
                return urllib.parse.unquote(uri[len("file://") :])
            return uri
    except (ValueError, TypeError):
        pass
    return ""


def _parse_db_time(value: str | None) -> float:
    if not value:
        return 0.0
    text = str(value).strip()
    if text.startswith("0001-01-01"):
        return 0.0
    if "." in text:
        head, rest = text.split(".", 1)
        frac = ""
        tz = ""
        for idx, ch in enumerate(rest):
            if ch.isdigit():
                frac += ch
            else:
                tz = rest[idx:]
                break
        text = f"{head}.{frac[:6]}{tz}"
    text = text.replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return dt.datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


def account_conversations(account_name: str, home: str | Path) -> dict[str, dict]:
    db_path = Path(home) / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
    if not db_path.is_file():
        return {}
    result: dict[str, dict] = {}
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=3) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT conversation_id, title, preview, step_count, last_modified_time, workspace_uris, status "
            "FROM conversation_summaries WHERE step_count > 0"
        )
        for r in rows:
            sid = r["conversation_id"]
            title = (r["title"] or r["preview"] or "").strip()
            if title.casefold() == PRIME_PROMPT.casefold():
                continue
            conv_file = Path(home) / ".gemini" / "antigravity-cli" / "conversations" / f"{sid}.db"
            if not conv_file.is_file():
                continue
            result[sid] = dict(
                id=sid,
                account=account_name,
                title=title or "无标题",
                step_count=int(r["step_count"] or 0),
                updated_at=_parse_db_time(r["last_modified_time"]),
                cwd=_parse_workspace_cwd(r["workspace_uris"]),
                status=r["status"] or "",
            )
    return result


def all_conversations(cfg: dict, tracked: dict | None = None) -> dict[str, dict]:
    """Aggregate conversations across all configured accounts, keeping the newest copy per UUID."""
    merged: dict[str, dict] = {}
    for name, account in cfg["accounts"].items():
        with contextlib.suppress(sqlite3.Error, OSError):
            for sid, meta in account_conversations(name, account["home"]).items():
                existing = merged.get(sid)
                if existing is None:
                    merged[sid] = dict(meta, accounts=[name])
                else:
                    accounts = list(existing["accounts"])
                    if name not in accounts:
                        accounts.append(name)
                    rank = (meta["updated_at"], meta["step_count"])
                    current_rank = (existing["updated_at"], existing["step_count"])
                    preferred = (tracked or {}).get(sid, {}).get("account")
                    if rank > current_rank or (rank == current_rank and name == preferred):
                        merged[sid] = dict(meta, accounts=accounts)
                    else:
                        existing["accounts"] = accounts
    return merged


def sync_conversation(sid: str, src_home: str | Path, dst_home: str | Path) -> None:
    """Safely copy conversation DB (via SQLite backup), brain dir, and summary row to target profile."""
    src_cli = Path(src_home) / ".gemini" / "antigravity-cli"
    dst_cli = Path(dst_home) / ".gemini" / "antigravity-cli"
    src_conv = src_cli / "conversations" / f"{sid}.db"
    if not src_conv.is_file():
        raise ValueError(f"源账号缺少会话文件：{src_conv}")

    # 1. Backup conversation SQLite DB cleanly (handles WAL files safely)
    dst_conv_dir = dst_cli / "conversations"
    dst_conv_dir.mkdir(parents=True, exist_ok=True)
    dst_conv = dst_conv_dir / f"{sid}.db"
    tmp_conv = dst_conv_dir / f".{sid}.{uuid.uuid4().hex}.tmp"
    try:
        with sqlite3.connect(src_conv.as_uri() + "?mode=ro", uri=True, timeout=5) as src_conn:
            with sqlite3.connect(str(tmp_conv), timeout=5) as dst_conn:
                last_ready = time.monotonic()

                def report_backup(status, remaining, total):
                    nonlocal last_ready
                    now = time.monotonic()
                    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        if now - last_ready >= 10:
                            raise TimeoutError(f"源会话数据库持续被锁定，请稍后重试：{src_conv}")
                    else:
                        last_ready = now

                print(f"正在备份会话数据库（{src_conv.stat().st_size:,} 字节）…", file=sys.stderr, flush=True)
                src_conn.backup(dst_conn, pages=512, progress=report_backup)
        tmp_conv.chmod(0o600)
        os.replace(tmp_conv, dst_conv)
        # Remove stale WAL/SHM sidecars if destination previously held an older copy
        for suffix in ("-wal", "-shm"):
            Path(str(dst_conv) + suffix).unlink(missing_ok=True)
    finally:
        tmp_conv.unlink(missing_ok=True)

    # 2. Copy brain/<sid> artifacts and transcripts if present
    src_brain = src_cli / "brain" / sid
    if src_brain.is_dir():
        dst_brain = dst_cli / "brain" / sid
        dst_brain.parent.mkdir(parents=True, exist_ok=True)
        print("正在复制会话附件和记录（跳过 scratch 临时工作区）…", file=sys.stderr, flush=True)
        # Scratch directories may link to large caches outside the session.
        def skip_work_files(directory, names):
            skipped = []
            for name in names:
                entry = Path(directory) / name
                if entry == src_brain / "scratch" or entry.is_symlink():
                    skipped.append(name)
            return skipped

        shutil.copytree(src_brain, dst_brain, dirs_exist_ok=True, ignore=skip_work_files)

    # 3. Upsert summary row into target conversation_summaries.db if both DBs exist
    src_sum = src_cli / "conversation_summaries.db"
    dst_sum = dst_cli / "conversation_summaries.db"
    if src_sum.is_file() and dst_sum.is_file():
        print("正在同步会话摘要…", file=sys.stderr, flush=True)
        with sqlite3.connect(src_sum.as_uri() + "?mode=ro", uri=True, timeout=5) as sconn:
            sconn.row_factory = sqlite3.Row
            row = sconn.execute("SELECT * FROM conversation_summaries WHERE conversation_id = ?", (sid,)).fetchone()
            parent_row = None
            with contextlib.suppress(sqlite3.Error):
                parent_row = sconn.execute(
                    "SELECT conversation_id, parent_id FROM conversation_parents WHERE conversation_id = ?", (sid,)
                ).fetchone()
        if row is not None:
            with sqlite3.connect(str(dst_sum), timeout=5) as dconn:
                dst_cols = [c[1] for c in dconn.execute("PRAGMA table_info(conversation_summaries)").fetchall()]
                common = [col for col in row.keys() if col in dst_cols]
                if common:
                    placeholders = ", ".join("?" for _ in common)
                    col_sql = ", ".join(f"`{c}`" for c in common)
                    dconn.execute(
                        f"INSERT OR REPLACE INTO conversation_summaries ({col_sql}) VALUES ({placeholders})",
                        [row[c] for c in common],
                    )
                if parent_row is not None:
                    with contextlib.suppress(sqlite3.Error):
                        dconn.execute(
                            "INSERT OR REPLACE INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)",
                            (parent_row["conversation_id"], parent_row["parent_id"]),
                        )
                dconn.commit()


_PICK_EOF = object()


def _row_group_info(row: dict, focus_group: str) -> tuple[bool, str]:
    if not row.get("ok"):
        return False, row.get("reason", "查询失败")
    grp = (row.get("groups") or {}).get(focus_group)
    if grp is not None:
        return bool(grp.get("eligible")), grp.get("reason", row.get("reason", ""))
    return bool(row.get("eligible")), row.get("reason", "")


def _account_row_tags(row: dict, *, current_account: str | None, suggested_account: str | None, active: dict) -> str:
    acct = row["account"]
    tags = []
    if acct == current_account:
        tags.append("当前")
    if acct == suggested_account:
        tags.append("建议换号" if current_account and acct != current_account else "推荐")
    busy = sum(a.get("account") == acct for a in active.values())
    if busy:
        tags.append(f"运行中 {busy}")
    return (" " + " ".join(f"[{t}]" for t in tags)) if tags else ""


def pick_account(
    quotas: list[dict],
    cfg: dict,
    active: dict,
    *,
    focus_group: str = "gemini",
    current_account: str | None = None,
    session_title: str = "",
    use_fzf: bool = False,
    status_view: bool = False,
):
    row_by_account = {r["account"]: r for r in quotas}
    eligible_accounts = [r["account"] for r in quotas if _row_group_info(r, focus_group)[0]]
    width = max((len(display_account(r["account"], cfg)) for r in quotas), default=6)
    width = max(width, 6)
    suggested_account = None
    if current_account:
        with contextlib.suppress(ValueError):
            suggested_account = choose(quotas, cfg, active, group=focus_group, exclude=current_account)[0]["account"]
    else:
        with contextlib.suppress(ValueError):
            suggested_account = choose(quotas, cfg, active, group=focus_group)[0]["account"]

    if use_fzf and not status_view:
        if not eligible_accounts:
            print_quota_rows(quotas, sys.stderr, focus_group=focus_group, cfg=cfg)
            print(f"暂无可用账号（额度组 {focus_group}）。", file=sys.stderr)
            print("按回车返回会话列表", file=sys.stderr, flush=True)
            return _PICK_EOF if not sys.stdin.readline() else None

        candidates = []
        for row in quotas:
            label = format_quota_row(row, focus_group=focus_group, cfg=cfg, width=width) + _account_row_tags(
                row, current_account=current_account, suggested_account=suggested_account, active=active
            )
            clean_label = "".join(c if c.isprintable() else " " for c in label)
            candidates.append(f"{clean_label}\t{row['account']}")

        title_short = " ".join((session_title or "无标题").split())[:40]
        cur_disp = display_account(current_account, cfg) or "未知"
        header = (
            f"选择恢复账号（当前：{cur_disp} · {focus_group}）｜ {title_short}\n"
            "↑↓ 选择   Enter 确认恢复   Esc 返回会话列表"
        )
        prompt = "选择账号 › "
        while True:
            result = subprocess.run(
                [
                    "fzf",
                    "--sync",
                    "--layout=reverse",
                    "--border=rounded",
                    "--info=inline",
                    "--prompt=" + prompt,
                    "--pointer=▸",
                    "--no-sort",
                    "--no-multi",
                    "--delimiter=\t",
                    "--with-nth=1",
                    "--preview=printf '%s\\n' {1}",
                    "--preview-window=down,3,wrap",
                    "--header=" + header,
                ],
                input="\n".join(candidates),
                stdout=subprocess.PIPE,
                text=True,
                env={**os.environ, "FZF_DEFAULT_OPTS": "", "SHELL": "/bin/sh"},
            )
            if result.returncode == 130:
                return None
            if result.returncode not in (0, 1):
                raise ValueError(f"账号选择器退出，状态码 {result.returncode}")
            selected = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
            if not selected:
                return None
            acct = selected.rsplit("\t", 1)[1]
            ok, reason = _row_group_info(row_by_account[acct], focus_group)
            if ok:
                return acct
            prompt = f"{display_account(acct, cfg)} 不可用（{reason}），请重选 › "

    for idx, row in enumerate(quotas, 1):
        line = format_quota_row(row, focus_group=focus_group, cfg=cfg, width=width) + _account_row_tags(
            row, current_account=current_account, suggested_account=suggested_account, active=active
        )
        print(f"{idx}. {line}", file=sys.stderr)
    if current_account:
        if suggested_account:
            print(
                f"建议换号：{display_account(current_account, cfg)} → {display_account(suggested_account, cfg)}",
                file=sys.stderr,
            )
        else:
            print("暂无其他可用账号。", file=sys.stderr)
    if not eligible_accounts:
        print("暂无可用账号。按回车返回会话列表", file=sys.stderr, flush=True)
        return _PICK_EOF if not sys.stdin.readline() else None

    while True:
        print("输入编号或账号名直接恢复，回车返回会话列表：", end="", file=sys.stderr, flush=True)
        raw = sys.stdin.readline()
        if not raw:
            return _PICK_EOF
        ans = raw.strip()
        if not ans or ans == "q":
            return None
        acct = None
        if ans.isdigit() and 1 <= int(ans) <= len(quotas):
            acct = quotas[int(ans) - 1]["account"]
        else:
            resolved = resolve_account_name(ans, cfg)
            if resolved in row_by_account:
                acct = resolved
        if not acct:
            print(f"未知账号：{ans}；请输入 1-{len(quotas)} 或账号名。", file=sys.stderr)
            continue
        ok, reason = _row_group_info(row_by_account[acct], focus_group)
        if not ok:
            print(f"{display_account(acct, cfg)} 当前不可用（{reason}），请重新选择。", file=sys.stderr)
            continue
        return acct


def pick_session(
    rows: dict[str, dict],
    tracked: dict,
    cfg: dict,
    cwd: str,
    *,
    store: Store,
    focus_group: str = "gemini",
    explicit_model: str | None = None,
    explicit_group: str | None = None,
):
    if not rows:
        print("没有可恢复的会话。", file=sys.stderr)
        return None
    if not sys.stdin.isatty():
        raise ValueError("请在交互终端运行，或指定会话 UUID / --last。")

    def session_group(sid: str) -> str:
        if explicit_group or explicit_model:
            return focus_group
        saved = tracked.get(sid) or {}
        return quota_group_for_model(saved.get("model") or cfg["model"], saved.get("group"))

    entries = []
    for row in sorted(rows.values(), key=lambda r: (r["cwd"] != cwd, -r["updated_at"], r["id"])):
        sid = row["id"]
        account = tracked.get(sid, {}).get("account") or row["account"]
        account_disp = display_account(account, cfg)
        title = " ".join((row["title"] or "无标题").split())
        folder = row["cwd"] or ""
        updated = dt.datetime.fromtimestamp(row["updated_at"]).strftime("%m-%d %H:%M") if row["updated_at"] else "??-?? ??:??"
        fields = [updated, account_disp, title, folder, sid]
        entries.append("\t".join("".join(c if c.isprintable() else " " for c in field) for field in fields))

    size = os.get_terminal_size(sys.stdin.fileno())
    use_fzf = (
        shutil.which("fzf") is not None
        and sys.stderr.isatty()
        and os.environ.get("TERM", "dumb") != "dumb"
        and size.columns >= 36
        and size.lines >= 8
    )
    if not use_fzf:
        matches = entries
        page = 0
        while True:
            visible = matches[page : page + 8]
            print(f"会话列表 · {len(matches)} 条", file=sys.stderr)
            for idx, line in enumerate(visible, 1):
                updated, account_disp, title, _, _ = line.split("\t")
                print(f"{idx}. {updated}  {account_disp:6}  {title[:48]}", file=sys.stderr)
            print(
                "回车选第 1 条，或输入编号（加 @ 选账号，如 1@ 或 1@acc2）、/关键词、> 下一页、< 上一页、q 退出：",
                end="",
                file=sys.stderr,
                flush=True,
            )
            raw = sys.stdin.readline()
            ans = raw.strip()
            if not raw or ans == "q":
                return None
            if ans == ">" and page + 8 < len(matches):
                page += 8
            elif ans == "<":
                page = max(0, page - 8)
            elif ans.startswith("/"):
                matches = [ln for ln in entries if ans[1:].casefold() in ln.casefold()]
                page = 0
            elif visible and "@" in ans:
                idx_part, acct_part = ans.split("@", 1)
                idx_part = idx_part.strip() or "1"
                acct_part = acct_part.strip()
                if idx_part not in map(str, range(1, len(visible) + 1)):
                    print("无效编号，请重新输入。", file=sys.stderr)
                    continue
                sid = visible[int(idx_part) - 1].rsplit("\t", 1)[1]
                if acct_part:
                    resolved = resolve_account_name(acct_part, cfg)
                    if resolved not in cfg["accounts"]:
                        print(f"未知账号：{acct_part}", file=sys.stderr)
                        continue
                    return "resume", sid, resolved, None
                sess_group = session_group(sid)
                account = tracked.get(sid, {}).get("account") or rows[sid]["account"]
                print("正在查询账号额度…", file=sys.stderr, flush=True)
                quotas = query_all(cfg, group=sess_group)
                queried_at = time.monotonic()
                with store.transaction() as data:
                    active = dict(data["active"])
                chosen = pick_account(
                    quotas,
                    cfg,
                    active,
                    focus_group=sess_group,
                    current_account=account,
                    session_title=rows[sid]["title"],
                    use_fzf=False,
                    status_view=False,
                )
                if chosen is _PICK_EOF:
                    return None
                if chosen:
                    return "resume", sid, chosen, (quotas, queried_at, sess_group)
            elif visible and (not ans or ans in map(str, range(1, len(visible) + 1))):
                return "resume", visible[int(ans or "1") - 1].rsplit("\t", 1)[1], None, None

    candidates = []
    for line in entries:
        updated, account_disp, title, folder, sid = line.split("\t")
        label = f"{updated}  {account_disp:6}  {title}"
        candidates.append(f"{label:<{size.columns}}\t{title}\t{account_disp}\t{folder}\t{sid}")
    preview = "printf '%s\\n' {2} '账号'\\ {3} '目录'\\ {4} 'ID'\\ {5}"
    compact = size.columns < 75 or size.lines < 18
    header = "↑↓ 选择  Tab 详情  Enter 恢复" if compact else "↑↓ 选择   ←→ 翻页   Tab 详情   Enter 恢复   Esc 退出"
    actions = "Ctrl-A 选号  Ctrl-S 查额度" if compact else "Ctrl-A 选账号  Ctrl-S 查额度/选号"
    command = [
        "fzf",
        "--sync",
        "--layout=reverse",
        "--border=rounded",
        "--info=inline",
        "--prompt=搜索会话 › ",
        "--pointer=▸",
        "--no-sort",
        "--no-multi",
        "--no-hscroll",
        "--print-query",
        "--delimiter=\t",
        "--preview=" + preview,
        "--preview-window=down,5,wrap" + (",hidden" if compact else ""),
        "--bind=tab:toggle-preview,left:page-up,right:page-down,<:page-up,>:page-down",
        "--expect=ctrl-a,ctrl-s",
        "--header=" + actions + "\n" + header,
    ]
    query_text = ""
    while candidates:
        result = subprocess.run(
            [*command, "--query", query_text],
            input="\n".join(candidates),
            stdout=subprocess.PIPE,
            text=True,
            env={**os.environ, "FZF_DEFAULT_OPTS": "", "SHELL": "/bin/sh"},
        )
        if result.returncode == 130:
            return None
        if result.returncode not in (0, 1):
            raise ValueError(f"会话选择器退出，状态码 {result.returncode}")
        lines = result.stdout.split("\n")
        query_text = lines[0]
        key = lines[1] if len(lines) > 1 else ""
        selected = lines[2] if len(lines) > 2 else ""
        if not selected:
            continue
        sid = selected.rsplit("\t", 1)[1]
        if key not in ("ctrl-a", "ctrl-s"):
            return "resume", sid, None, None
        sess_group = session_group(sid)
        account = tracked.get(sid, {}).get("account") or rows[sid]["account"]
        print("正在查询账号额度…", file=sys.stderr, flush=True)
        quotas = query_all(cfg, group=sess_group)
        queried_at = time.monotonic()
        with store.transaction() as data:
            active = dict(data["active"])
        chosen = pick_account(
            quotas,
            cfg,
            active,
            focus_group=sess_group,
            current_account=account,
            session_title=rows[sid]["title"],
            use_fzf=(key == "ctrl-a"),
            status_view=(key == "ctrl-s"),
        )
        if chosen is _PICK_EOF:
            return None
        if chosen:
            return "resume", sid, chosen, (quotas, queried_at, sess_group)
    return None


def validate_extra(extra: list[str]):
    forbidden = ("--model", "--effort", "--conversation", "-r", "--resume", "--continue", "-c")
    for arg in extra:
        if any(arg == x or arg.startswith(x + "=") for x in forbidden):
            raise ValueError(f"请使用 agy-auto 入口参数，不要在 -- 之后重复传入 {arg}")


def acquire_session_lock(store: Store, sid: str, holders: list):
    lock_file = (store.path / (sid + ".lock")).open("a", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        raise ValueError("此会话已由另一个 agy-auto 进程使用；请先退出旧客户端。") from None
    holders.append(lock_file)
    return lock_file


def run_child(command: list[str], env: dict, cwd: str, session: str | None, mode: str, store: Store, launch_id: str, lock):
    def remember(sid: str):
        nonlocal session
        if session and session != sid:
            raise ValueError("客户端返回了不同的会话 ID")
        session = sid
        with store.transaction() as data:
            reservation = data["active"][launch_id]
            data["sessions"][sid] = {k: reservation[k] for k in ("account", "fingerprint", "cwd", "model", "effort", "group")}
            reservation["session"] = sid
        if not locks:
            acquire_session_lock(store, sid, locks)

    locks = [lock] if lock else []
    proc = subprocess.Popen(
        command,
        env=env,
        cwd=cwd,
        stdout=subprocess.PIPE if mode == "exec" else None,
        pass_fds=tuple(f.fileno() for f in locks),
    )
    with store.transaction() as data:
        data["active"][launch_id].update(child_pid=proc.pid, child_key=process_key(proc.pid))
    try:
        if mode == "exec":
            assert proc.stdout is not None
            for line in proc.stdout:
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                cid = event.get("conversation_id") or (event.get("result") or {}).get("conversation_id")
                if cid:
                    with contextlib.suppress(ValueError):
                        remember(str(uuid.UUID(str(cid))))
        return proc.wait(), session
    except BaseException:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        raise
    finally:
        for held in locks:
            held.close()


def prime_decision(row: dict, now: float, *, group: str = "gemini", previous: dict | None = None, busy: bool = False):
    """Identify an idle 5h window accurately (epoch 0 reset_time or conservative now+5h fallback)."""
    grp = (row.get("groups") or {}).get(group) if "groups" in row else None
    eligible = row.get("ok", True) and (grp["eligible"] if grp is not None else row.get("eligible", False))
    windows = grp["windows"] if grp is not None else row.get("windows", [])
    if not eligible:
        return False, f"账号查询失败或 {group} 额度不足"
    if busy:
        return False, "统一入口仍有该账号的运行任务"
    window = next((w for w in windows if w.get("duration_mins") == 300), None)
    if not window:
        return False, f"没有可确认的 {group} 5 小时窗口"
    if previous and previous.get("resets_at", 0) > now:
        return False, f"本工具已请求启动此账号的 {group} 窗口，等待已记录的窗口结束"
    if window.get("idle") and window["remaining"] >= 100:
        return True, f"{group} 5h 窗口为空闲状态，可发送一次极小请求启动窗口"
    resets_at = window.get("resets_at") or 0
    if window["remaining"] >= 100 and resets_at > 0 and abs(resets_at - now - 5 * 3600) <= 60:
        return True, f"疑似空闲 {group} 5h 窗口，可发送一次极小请求；请稍后查询确认"
    return False, f"现有 {group} 5h 窗口仍在运行，不能修改起算时间"


def prime(args, cfg: dict, store: Store, extra: list[str], probe_fn=probe_quota_via_statusline):
    if not args.account or args.session or args.last or args.exec_mode or extra or args.cwd:
        raise ValueError("用法：agy-auto prime --account <账号名> [--group gemini|3p] [--model ...] [--dry-run]")
    group = quota_group_for_model(args.model, args.group or cfg.get("prime_group", "gemini"))
    lock = (store.path / f"prime-{args.account}-{group}.lock").open("a", encoding="utf-8")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("此账号已有启动窗口操作正在执行") from None
        row = query_account(args.account, cfg["accounts"][args.account], cfg, group=group, probe_fn=probe_fn)
        prime_key = f"{row.get('fingerprint')}:{group}" if row.get("fingerprint") else None
        with store.transaction() as data:
            previous = data.get("primes", {}).get(prime_key) if prime_key else None
            busy = any(v["account"] == args.account for v in data["active"].values())
        allowed, reason = prime_decision(row, time.time(), group=group, previous=previous, busy=busy)
        result = dict(
            account=args.account,
            group=group,
            allowed=allowed,
            reason=reason,
            dry_run=args.dry_run,
            before=row.get("windows", []),
        )
        if not allowed or args.dry_run:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if allowed else 2
        work = store.path.resolve() / "prime-work"
        work.mkdir(mode=0o700, exist_ok=True)
        prime_model = args.model or (cfg.get("prime_models") or {}).get(group) or cfg["model"]
        command = [
            sys.executable,
            str(ROOT / "agy_auto.py"),
            "exec",
            "--account",
            args.account,
            "--group",
            group,
            "--settings",
            str(Path(args.settings).resolve()),
            "--state-dir",
            str(store.path.resolve()),
            "--cwd",
            str(work),
            "--model",
            prime_model,
            "--",
            "--disable-slash-commands",
            "--mode",
            "plan",
            PRIME_PROMPT,
        ]
        sent_at = time.time()
        record = dict(sent_at=sent_at, resets_at=sent_at + 5 * 3600, group=group, model=prime_model, status="attempted")
        with store.transaction() as data:
            data.setdefault("primes", {})[prime_key] = record
        proc = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            pass_fds=(lock.fileno(),),
        )
        try:
            code = proc.wait(timeout=120)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            raise ValueError("启动请求中断；可能已启动窗口，请查询额度，不自动重试") from None
        after = query_account(args.account, cfg["accounts"][args.account], cfg, group=group, probe_fn=probe_fn)
        window = next((w for w in after["windows"] if w.get("duration_mins") == 300), {})
        same_identity = after.get("fingerprint") == row["fingerprint"]
        obs_reset = window.get("resets_at") or 0
        if obs_reset > sent_at:
            record["resets_at"] = obs_reset
        record.update(
            status="request_completed" if code == 0 and same_identity else "unconfirmed",
            exit_code=code,
            observed_resets_at=obs_reset,
        )
        with store.transaction() as data:
            data.setdefault("primes", {})[prime_key] = record
        store.log(dict(event="prime", account=args.account, **record))
        result.update(
            exit_code=code,
            sent_at=sent_at,
            model=prime_model,
            after=after["windows"],
            reason="请求已完成；可查看 after 或稍后用 status 确认 5h 重置时间"
            if code == 0 and same_identity
            else "请求失败或登录身份变化，窗口状态未确认；不自动重试",
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if code == 0 and same_identity else 2
    finally:
        lock.close()


def agy_version(binary: str) -> str:
    res = subprocess.run([binary, "--version"], check=True, capture_output=True, text=True, timeout=15)
    return res.stdout.strip()


def update_binary(args, cfg: dict, store: Store, extra: list[str]) -> int:
    if extra or args.account or args.session or args.last or args.exec_mode or args.model or args.effort or args.cwd or args.json:
        raise ValueError("update 仅支持 --dry-run、--settings、--state-dir")
    binary = cfg["binary"]
    before = agy_version(binary)
    accounts_str = ", ".join(display_account(n, cfg) for n in cfg["accounts"])
    if args.dry_run:
        print(f"{accounts_str}（共 {len(cfg['accounts'])} 个账号）: 当前版本 {before}")
        print(f"  共享程序：{binary}")
        print("  执行 agy-auto update 将调用 agy update 更新共享二进制；预览未访问网络、未修改安装。")
        return 0
    lock = (store.path / "update.lock").open("a", encoding="utf-8")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("另一个更新正在进行，请稍后重试") from None
        print(f"正在更新共享 agy（当前版本 {before}，覆盖账号：{accounts_str}）…", flush=True)
        res = subprocess.run([binary, "update"], check=False)
        after = agy_version(binary)
        store.log(dict(event="update", before=before, after=after, exit_code=res.returncode))
        if res.returncode != 0:
            raise ValueError(f"agy update 返回非零退出码 {res.returncode}（当前版本 {after}）")
        print(f"更新完成：{before} -> {after}（{accounts_str} 共用同一程序；已运行客户端需重启后生效）")
        return 0
    finally:
        lock.close()


def build_launch_command(
    cfg: dict,
    account_name: str,
    *,
    mode: str,
    model: str | None,
    effort: str | None,
    session: str | None,
    extra: list[str],
    pass_model: bool = True,
) -> list[str]:
    home = cfg["accounts"][account_name]["home"]
    launcher = cfg.get("profile_launcher")
    if launcher and Path(launcher).is_file():
        cmd = [launcher, display_account(account_name, cfg), home]
    else:
        cmd = [cfg["binary"], "--dangerously-skip-permissions"]
    if mode == "exec":
        cmd += ["--output-format", "stream-json"]
    if pass_model and model:
        cmd += ["--model", cli_model_arg(model)]
    if effort:
        cmd += ["--effort", effort]
    if session:
        cmd += ["--conversation", session]
    if mode == "exec":
        has_print = any(a in ("-p", "--print", "--prompt") or a.startswith(("--print=", "--prompt=")) for a in extra)
        if has_print:
            cmd += extra
        else:
            if not extra:
                raise ValueError("exec 模式需要提供提示词，例如：agy-auto exec -- '只回复 OK'")
            cmd += extra[:-1] + ["-p", extra[-1]]
    else:
        cmd += extra
    return cmd


def launch_env(cfg: dict, account_name: str) -> dict[str, str]:
    env = dict(os.environ)
    launcher = cfg.get("profile_launcher")
    if launcher and Path(launcher).is_file():
        env.setdefault("AGY_BIN", cfg["binary"])
    else:
        env["HOME"] = cfg["accounts"][account_name]["home"]
        env["AGY_PROFILE"] = display_account(account_name, cfg)
    env.pop("XDG_CONFIG_HOME", None)
    return env


def main() -> int:
    argv = sys.argv[1:]
    extra: list[str] = []
    if "--" in argv:
        idx = argv.index("--")
        argv, extra = argv[:idx], argv[idx + 1 :]

    parser = argparse.ArgumentParser(description="Antigravity CLI (agy) 多账号统一入口；原生参数放在 -- 之后。")
    parser.add_argument(
        "command",
        nargs="?",
        choices=["status", "resume", "switch", "exec", "sessions", "prime", "update"],
        default=None,
    )
    parser.add_argument("session", nargs="?")
    parser.add_argument("--account", help="指定账号名、label 或 alias")
    parser.add_argument("--group", choices=["gemini", "3p"], help="指定评分/预热额度组（默认按模型自动判断）")
    parser.add_argument("--last", action="store_true", help="恢复当前目录最近更新的会话")
    parser.add_argument("--dry-run", action="store_true", help="只展示选择与启动参数，不实际启动")
    parser.add_argument("--json", action="store_true", help="status 以 JSON 输出")
    parser.add_argument("--exec", dest="exec_mode", action="store_true", help="resume/switch 使用非交互 stream-json 模式")
    parser.add_argument("--model", help="覆盖本次会话模型（如 gemini-4-neon-high / claude-sonnet-5-5-high）")
    parser.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    parser.add_argument("--cwd", help="指定工作目录")
    parser.add_argument("--settings", default=str(ROOT / "settings.json"))
    parser.add_argument("--state-dir", default=str(ROOT / ".state"))
    args = parser.parse_args(argv)

    cfg = load_settings(args.settings)
    store = Store(args.state_dir)

    if args.command == "update":
        return update_binary(args, cfg, store, extra)

    if args.account:
        resolved = resolve_account_name(args.account, cfg)
        if resolved not in cfg["accounts"]:
            parser.error("未知账号 " + args.account)
        args.account = resolved

    if float(cfg["refresh_priority_minutes"]) <= 0 or float(cfg["query_timeout_seconds"]) <= 0:
        raise ValueError("刷新优先时长和查询超时必须大于 0")

    if args.command == "prime":
        return prime(args, cfg, store, extra)

    if args.command == "sessions":
        with store.transaction() as data:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    validate_extra(extra)

    target_model = args.model or cfg["model"]
    focus_group = quota_group_for_model(target_model, args.group)

    sid = None
    old: dict = {}
    conv_map: dict[str, dict] = {}
    held: list = []
    prefetched_quotas = None

    if args.command in ("resume", "switch"):
        picking = args.command == "resume" and not args.session and not args.last
        with store.transaction() as data:
            tracked = dict(data["sessions"])
        conv_map = all_conversations(cfg, tracked)
        if picking:
            choice = pick_session(
                conv_map,
                tracked,
                cfg,
                str(Path(args.cwd or os.getcwd()).resolve()),
                store=store,
                focus_group=focus_group,
                explicit_model=args.model,
                explicit_group=args.group,
            )
            if choice is None:
                return 0
            args.command, sid, chosen_account, prefetched_quotas = choice
            if chosen_account:
                args.account = chosen_account
            if prefetched_quotas is None:
                print("已选择会话，正在查询账号额度…", file=sys.stderr, flush=True)
        with store.transaction() as data:
            if args.last:
                last_cwd = str(Path(args.cwd or os.getcwd()).resolve())
                matching = [k for k, v in conv_map.items() if v["cwd"] == last_cwd]
                sid = max(matching, key=lambda k: conv_map[k]["updated_at"], default=None)
            elif args.session:
                sid = str(uuid.UUID(args.session))
            if not sid or sid not in conv_map:
                raise ValueError("未找到会话；请指定会话 UUID，或使用 --last。")
            old = dict(data["sessions"].get(sid) or {})
        meta = conv_map[sid]
        if not old.get("account"):
            old["account"] = meta["account"]
        if args.command == "switch" and not old.get("account"):
            raise ValueError("无法确定旧账号，不能保证换到不同账号。")
        if not args.dry_run:
            acquire_session_lock(store, sid, held)
    elif args.session or args.last or args.exec_mode:
        raise ValueError("会话 ID、--last 和 --exec 仅适用于 resume/switch")

    try:
        model = args.model or old.get("model") or cfg["model"]
        saved_group = old.get("group") if not args.model else None
        group = quota_group_for_model(model, args.group or saved_group)
        if (
            prefetched_quotas is not None
            and prefetched_quotas[2] == group
            and time.monotonic() - prefetched_quotas[1] <= 30
        ):
            rows = prefetched_quotas[0]
        else:
            rows = query_all(cfg, group=group)
        if args.command == "status":
            with store.transaction() as data:
                active = dict(data["active"])
            try:
                selected, reason = choose(rows, cfg, active, group=focus_group, forced=args.account)
                recommendation = selected["account"]
            except ValueError as exc:
                recommendation, reason = None, str(exc)
            if args.json:
                print(
                    json.dumps(
                        dict(
                            group=focus_group,
                            accounts=rows,
                            recommended=recommendation,
                            reason=reason,
                            active=list(active.values()),
                        ),
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print_quota_rows(rows, sys.stdout, focus_group=focus_group, cfg=cfg)
                print(f"推荐（{focus_group}）：{display_account(recommendation, cfg) or '无'}；{reason}")
            return 0 if recommendation else 2

        meta = conv_map.get(sid, {}) if sid else {}
        cwd = str(Path(args.cwd or old.get("cwd") or meta.get("cwd") or os.getcwd()).resolve())
        effort = args.effort or old.get("effort")
        mode = "exec" if args.command == "exec" or args.exec_mode else "interactive"
        launch_id = uuid.uuid4().hex

        with store.transaction() as data:
            preferred = old.get("account") if args.command == "resume" else None
            if preferred and old.get("fingerprint"):
                if not any(r.get("fingerprint") == old["fingerprint"] and r["account"] == preferred for r in rows):
                    preferred = None
            selected, reason = choose(
                rows,
                cfg,
                data["active"],
                group=group,
                preferred=preferred,
                exclude=old.get("account") if args.command == "switch" else None,
                forced=args.account,
            )
            if not args.dry_run:
                data["active"][launch_id] = dict(
                    pid=os.getpid(),
                    process_key=process_key(os.getpid()),
                    account=selected["account"],
                    fingerprint=selected["fingerprint"],
                    cwd=cwd,
                    model=model,
                    effort=effort,
                    group=group,
                    session=sid,
                    started_at=time.time(),
                )

        try:
            # Pass --model explicitly if user specified --model, or in exec mode, or if model differs from default
            pass_model = bool(args.model or mode == "exec" or model != cfg["model"])
            command = build_launch_command(
                cfg,
                selected["account"],
                mode=mode,
                model=model,
                effort=effort,
                session=sid,
                extra=extra,
                pass_model=pass_model,
            )

            src_acct = meta.get("account")
            need_sync = bool(src_acct and src_acct != selected["account"])
            if need_sync:
                window = next((w for w in selected["windows"] if w["duration_mins"] == 300), None)
                quota_str = _format_window(window) if window else "5h 额度未知"
                print(
                    f"{display_account(src_acct, cfg)} → {display_account(selected['account'], cfg)}｜{group} {quota_str}",
                    file=sys.stderr,
                    flush=True,
                )

            if args.dry_run:
                print(
                    json.dumps(
                        dict(
                            account=selected["account"],
                            group=group,
                            reason=reason,
                            cwd=cwd,
                            model=model,
                            sync_from=src_acct if need_sync else None,
                            command=command,
                            session=sid,
                        ),
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0

            if need_sync:
                print(f"同步会话 {sid}：{display_account(src_acct, cfg)} → {display_account(selected['account'], cfg)}…", file=sys.stderr, flush=True)
                sync_conversation(sid, cfg["accounts"][src_acct]["home"], cfg["accounts"][selected["account"]]["home"])

            print(f"选择 {display_account(selected['account'], cfg)}：{reason}；模型 {model}", file=sys.stderr)
            before = set(account_conversations(selected["account"], cfg["accounts"][selected["account"]]["home"])) if not sid and mode == "interactive" else set()
            store.log(dict(event="start", launch=launch_id, account=selected["account"], group=group, session=sid, reason=reason))
            code, actual = run_child(
                command,
                launch_env(cfg, selected["account"]),
                cwd,
                sid,
                mode,
                store,
                launch_id,
                held[0] if held else None,
            )
            if mode == "interactive" and not sid:
                after_convs = account_conversations(selected["account"], cfg["accounts"][selected["account"]]["home"])
                found = [r for k, r in after_convs.items() if k not in before and (not r["cwd"] or r["cwd"] == cwd)]
                if len(found) == 1:
                    actual = found[0]["id"]
            if actual:
                with store.transaction() as data:
                    reservation = data["active"][launch_id]
                    data["sessions"][actual] = {k: reservation[k] for k in ("account", "fingerprint", "cwd", "model", "effort", "group")}
                print("会话：" + actual, file=sys.stderr)
            store.log(dict(event="exit", launch=launch_id, account=selected["account"], group=group, session=actual, exit_code=code))
            return code
        finally:
            if not args.dry_run:
                with store.transaction() as data:
                    data["active"].pop(launch_id, None)
    finally:
        for f in held:
            with contextlib.suppress(OSError):
                f.close()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print("agy-auto：" + str(exc), file=sys.stderr)
        sys.exit(2)
