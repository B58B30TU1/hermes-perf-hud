"""Passive, multi-channel Gateway dashboard for Perf HUD.

This module is deliberately independent from the session aggregate that powers the
status-bar chip. It groups real provider traffic by channel and model, observes
stream progress without retaining text, and merges per-process snapshots on read.
No benchmark requests, host internals, prompts, responses or credentials.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import statistics
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

MAX_HISTORY = 40
MIN_DECODE_SECONDS = 0.25
STORE_MODULE = "hermes_perf_hud_plan_dashboard"
_SESSION_CACHE: dict[str, tuple[float, dict]] = {}


def session_metadata(session_id: str, platform: str = "") -> dict:
    """Resolve a session title/channel read-only; fall back to the public ID."""
    if not session_id:
        return {"session_id": "", "session_name": "", "session_channel": platform}
    now = time.time()
    cached = _SESSION_CACHE.get(session_id)
    if cached and now - cached[0] < 60:
        return dict(cached[1])
    result = {"session_id": session_id, "session_name": session_id,
              "session_channel": platform}
    home = os.environ.get("HERMES_HOME")
    if home:
        db = Path(home) / "state.db"
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            try:
                row = con.execute(
                    "SELECT title, display_name, source FROM sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
            finally:
                con.close()
            if row:
                result["session_name"] = str(row[0] or row[1] or session_id)
                result["session_channel"] = str(row[2] or platform)
        except (sqlite3.Error, OSError):
            pass
    _SESSION_CACHE[session_id] = (now, dict(result))
    return result


def _number(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def _optional_int(mapping: dict, key: str) -> Optional[int]:
    value = mapping.get(key)
    if value is None:
        return None
    return int(_number(value))


def channel_for(base_url: str, provider: str = "") -> str:
    """Return a display channel without probing the endpoint.

    Agent/Coding Plan are identified by their public Ark API paths. RFC1918,
    loopback and common container hostnames are labelled Local. Everything else
    keeps its provider/host identity instead of being forced into a plan bucket.
    """
    url = str(base_url or "")
    if "/api/plan/v3" in url:
        return "Agent Plan"
    if "/api/coding/v3" in url:
        return "Coding Plan"
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    if host in {"127.0.0.1", "localhost", "::1", "host.docker.internal"}:
        return "Local"
    if host.startswith(("192.168.", "10.")) or host.endswith(".local"):
        return "Local"
    if host.startswith("172."):
        try:
            if 16 <= int(host.split(".")[1]) <= 31:
                return "Local"
        except (ValueError, IndexError):
            pass
    if "deepseek" in host or str(provider).lower() == "deepseek":
        return "DeepSeek"
    return host or str(provider) or "Other"


def _event_key(event: dict) -> str:
    session = str(event.get("session_id") or "")
    turn = str(event.get("turn_id") or event.get("api_request_id") or "")
    iteration = int(_number(event.get("api_call_count", event.get("iteration", 0))))
    return f"{session}|{turn}|{iteration}"


def _stream_key(event: dict) -> str:
    return _event_key(event)


def _route_key(model: str, base_url: str, provider: str = "") -> str:
    return f"{channel_for(base_url, provider)}|{model or 'unknown'}"


def _new_route(model: str, base_url: str, provider: str = "") -> dict:
    return {
        "model": model or "unknown",
        "channel": channel_for(base_url, provider),
        "provider": provider or "",
        "base_url": base_url or "",
        "ratio": 0.5,
        "ratio_samples": 0,
        "history": [],
        "last": None,
    }


def _record_identity(record: dict) -> str:
    if record.get("event_id"):
        return str(record["event_id"])
    return "|".join(str(record.get(key) or "") for key in
                    ("ts", "duration_s", "task", "platform", "status_code"))


class PlanDashboard:
    """One process's writer plus a merged, read-only view of all local writers."""

    def __init__(self, data_dir: Path, *, pid: Optional[int] = None,
                 session_resolver=None) -> None:
        self.root = Path(data_dir) / "plan-dashboard"
        self.state_file = self.root / f"state-{pid or os.getpid()}.json"
        self._session_resolver = session_resolver or session_metadata
        self._lock = threading.RLock()
        self._routes: dict[str, dict] = {}
        self._active: dict[str, dict] = {}
        self._loaded = False
        self._last_write = 0.0

    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError):
            return
        for key, value in (data.get("routes") or {}).items():
            if not isinstance(value, dict):
                continue
            route = _new_route(str(value.get("model") or ""),
                               str(value.get("base_url") or ""), str(value.get("provider") or ""))
            route["ratio"] = min(5.0, max(0.02, _number(value.get("ratio"), 0.5)))
            route["ratio_samples"] = int(_number(value.get("ratio_samples")))
            route["history"] = [r for r in (value.get("history") or []) if isinstance(r, dict)][-MAX_HISTORY:]
            route["last"] = route["history"][-1] if route["history"] else None
            self._routes[key] = route

    def _write_locked(self, *, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_write < 0.45:
            return
        self._last_write = now
        self.root.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "updated_at": now, "routes": self._routes, "active": self._active}
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def _find_active_locked(self, event: dict) -> tuple[str, Optional[dict]]:
        key = _stream_key(event)
        if key in self._active:
            return key, self._active[key]
        session = str(event.get("session_id") or "")
        model = str(event.get("model") or "")
        candidates = [(key, value) for key, value in self._active.items()
                      if value.get("session_id") == session and
                      (not model or value.get("model") == model)]
        if candidates:
            candidates.sort(key=lambda item: _number(item[1].get("started_at")), reverse=True)
            return candidates[0]
        return key, None

    def pre(self, event: dict) -> None:
        model = str(event.get("model") or "unknown")
        base_url = str(event.get("base_url") or "")
        provider = str(event.get("provider") or "")
        key = _event_key(event)
        with self._lock:
            self._load_locked()
            self._active[key] = {
                "session_id": str(event.get("session_id") or ""),
                "turn_id": str(event.get("turn_id") or ""),
                "iteration": int(_number(event.get("api_call_count"))),
                "request_id": str(event.get("api_request_id") or ""),
                "model": model, "channel": channel_for(base_url, provider),
                "base_url": base_url, "provider": provider,
                "platform": str(event.get("platform") or event.get("surface") or ""),
                "task": str(event.get("aux_task") or "main"),
                "started_at": _number(event.get("started_at"), time.time()),
                "first_delta_at": None, "last_delta_at": None,
                "chars": 0, "deltas": 0, "events": [],
            }
            self._routes.setdefault(_route_key(model, base_url, provider),
                                    _new_route(model, base_url, provider))
            self._write_locked(force=True)

    def stream(self, event: dict, phase: str) -> None:
        now = time.time()
        with self._lock:
            self._load_locked()
            key, active = self._find_active_locked(event)
            if active is None and phase == "start":
                model = str(event.get("model") or "unknown")
                provider = str(event.get("provider") or "")
                active = {
                    "session_id": str(event.get("session_id") or ""),
                    "turn_id": str(event.get("turn_id") or ""),
                    "iteration": int(_number(event.get("iteration"))),
                    "request_id": "", "model": model,
                    "channel": channel_for("", provider), "base_url": "", "provider": provider,
                    "platform": str(event.get("surface") or ""), "task": "main",
                    "started_at": now, "first_delta_at": None, "last_delta_at": None,
                    "chars": 0, "deltas": 0, "events": [],
                }
                self._active[key] = active
            if active is None:
                return
            if phase == "start":
                active["stream_started_at"] = now
            elif phase == "delta":
                text = event.get("delta")
                count = len(text) if isinstance(text, str) else 0
                if count <= 0:
                    return
                if active.get("first_delta_at") is None:
                    active["first_delta_at"] = now
                active["last_delta_at"] = now
                active["chars"] = int(active.get("chars") or 0) + count
                active["deltas"] = int(active.get("deltas") or 0) + 1
                events = list(active.get("events") or []) + [[now, count]]
                active["events"] = [item for item in events if now - _number(item[0]) <= 7.0][-512:]
            elif phase == "end":
                active["stream_ended_at"] = now
            # The first delta must be visible immediately; later deltas stay throttled.
            self._write_locked(force=phase == "delta" and active.get("deltas") == 1)

    def post(self, event: dict) -> None:
        model = str(event.get("model") or event.get("response_model") or "unknown")
        base_url = str(event.get("base_url") or "")
        provider = str(event.get("provider") or "")
        ended = _number(event.get("ended_at"), time.time())
        started = _number(event.get("started_at"), ended)
        duration = max(0.001, _number(event.get("api_duration"), ended - started))
        raw_usage = event.get("usage")
        usage: dict = raw_usage if isinstance(raw_usage, dict) else {}
        output = int(_number(usage.get("output_tokens", usage.get("completion_tokens"))))
        first = _number(event.get("first_chunk_at"), 0.0)
        stream_duration = max(0.0, ended - first) if first > 0 else None
        decode_tps = (
            output / stream_duration
            if stream_duration is not None and stream_duration >= MIN_DECODE_SECONDS
            else None
        )
        with self._lock:
            self._load_locked()
            key, active = self._find_active_locked(event)
            chars = int((active or {}).get("chars") or 0)
            route = self._routes.setdefault(_route_key(model, base_url, provider),
                                            _new_route(model, base_url, provider))
            if chars >= 20 and output > 0 and int(_number(event.get("assistant_tool_call_count"))) == 0:
                sample = output / chars
                if 0.02 <= sample <= 5.0:
                    samples = int(route.get("ratio_samples") or 0)
                    weight = min(0.45, 1.0 / (1.0 + samples))
                    route["ratio"] = (1.0 - weight) * _number(route.get("ratio"), 0.5) + weight * sample
                    route["ratio_samples"] = samples + 1
            record = {
                "event_id": str(event.get("api_request_id") or f"{key}:{ended}"),
                **self._session_resolver(
                    str(event.get("session_id") or (active or {}).get("session_id") or ""),
                    str(event.get("platform") or (active or {}).get("platform") or ""),
                ),
                "ts": ended,
                "input_tokens": _optional_int(usage, "input_tokens"),
                "output_tokens": output,
                "cache_read_tokens": _optional_int(usage, "cache_read_tokens"),
                "cache_write_tokens": _optional_int(usage, "cache_write_tokens"),
                "reasoning_tokens": _optional_int(usage, "reasoning_tokens"),
                "ttft_s": max(0.0, first - started) if first > 0 else None,
                "duration_s": duration, "stream_duration_s": stream_duration,
                "decode_tps": decode_tps, "total_tps": output / duration,
                "finish_reason": event.get("finish_reason"),
                "task": str(event.get("aux_task") or (active or {}).get("task") or "main"),
                "platform": str(event.get("platform") or (active or {}).get("platform") or ""),
            }
            route["history"] = (list(route.get("history") or []) + [record])[-MAX_HISTORY:]
            route["last"] = record
            self._active.pop(key, None)
            request_id = str(event.get("api_request_id") or "")
            if request_id:
                for alias in [k for k, v in self._active.items() if v.get("request_id") == request_id]:
                    self._active.pop(alias, None)
            self._write_locked(force=True)

    def error(self, event: dict) -> None:
        model = str(event.get("model") or "unknown")
        base_url = str(event.get("base_url") or "")
        provider = str(event.get("provider") or "")
        ended = _number(event.get("ended_at"), time.time())
        started = _number(event.get("started_at"), ended)
        duration = max(0.001, _number(event.get("api_duration"), ended - started))
        with self._lock:
            self._load_locked()
            key, active = self._find_active_locked(event)
            route = self._routes.setdefault(_route_key(model, base_url, provider),
                                            _new_route(model, base_url, provider))
            record = {
                "event_id": str(event.get("api_request_id") or f"{key}:{ended}"),
                **self._session_resolver(
                    str(event.get("session_id") or (active or {}).get("session_id") or ""),
                    str(event.get("platform") or (active or {}).get("platform") or ""),
                ),
                "ts": ended, "input_tokens": None, "output_tokens": 0,
                "cache_read_tokens": None, "cache_write_tokens": None, "reasoning_tokens": None,
                "ttft_s": None, "duration_s": duration, "stream_duration_s": None,
                "decode_tps": None, "total_tps": None, "error": True,
                "error_type": str((event.get("error") or {}).get("type") or
                                  event.get("error_type") or event.get("reason") or "request_error")[:80],
                "status_code": event.get("status_code") if isinstance(event.get("status_code"), int) else None,
                "task": str(event.get("aux_task") or (active or {}).get("task") or "main"),
                "platform": str(event.get("platform") or (active or {}).get("platform") or ""),
            }
            route["history"] = (list(route.get("history") or []) + [record])[-MAX_HISTORY:]
            route["last"] = record
            self._active.pop(key, None)
            request_id = str(event.get("api_request_id") or "")
            if request_id:
                for alias in [k for k, v in self._active.items() if v.get("request_id") == request_id]:
                    self._active.pop(alias, None)
            self._write_locked(force=True)

    def _merged(self) -> dict:
        routes: dict[str, dict] = {}
        active: dict[str, dict] = {}
        latest = None
        try:
            files = list(self.root.glob("state-*.json"))
        except OSError:
            files = []
        for path in files:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError, TypeError):
                continue
            latest = max(latest or 0.0, _number(data.get("updated_at"), path.stat().st_mtime))
            for raw_key, value in (data.get("active") or {}).items():
                if not isinstance(value, dict):
                    continue
                identity = str(value.get("request_id") or f"{path.name}:{raw_key}")
                previous = active.get(identity)
                stamp = value.get("last_delta_at") or value.get("started_at") or 0
                old = (previous or {}).get("last_delta_at") or (previous or {}).get("started_at") or 0
                if previous is None or stamp >= old:
                    active[identity] = value
            for key, value in (data.get("routes") or {}).items():
                if not isinstance(value, dict):
                    continue
                route = routes.setdefault(key, {
                    "model": value.get("model"), "channel": value.get("channel"),
                    "provider": value.get("provider"), "base_url": value.get("base_url"),
                    "history": [], "ratio": 0.5, "ratio_samples": 0,
                })
                samples = int(_number(value.get("ratio_samples")))
                if samples > 0:
                    total = int(route["ratio_samples"]) + samples
                    route["ratio"] = (route["ratio"] * route["ratio_samples"] +
                                      _number(value.get("ratio"), 0.5) * samples) / total
                    route["ratio_samples"] = total
                route["history"].extend(r for r in (value.get("history") or []) if isinstance(r, dict))
        for route in routes.values():
            unique = {_record_identity(record): record for record in route["history"]}
            route["history"] = sorted(unique.values(), key=lambda r: _number(r.get("ts")))[-MAX_HISTORY:]
            route["last"] = route["history"][-1] if route["history"] else None
        return {"routes": routes, "active": active, "updated_at": latest, "writers": len(files)}


def _weighted_rate(records: list[dict], rate_key: str, time_key: str) -> Optional[float]:
    rows = [r for r in records if r.get(rate_key) is not None and _number(r.get(time_key)) > 0]
    seconds = sum(_number(r[time_key]) for r in rows)
    return sum(int(r.get("output_tokens") or 0) for r in rows) / seconds if seconds > 0 else None


def _token_sum(records: list[dict], key: str) -> Optional[int]:
    rows = [r for r in records if r.get(key) is not None]
    return sum(int(r[key]) for r in rows) if rows else None


def _public_active(active: dict, ratio: float, now: float) -> dict:
    events = [e for e in (active.get("events") or []) if isinstance(e, list) and len(e) == 2]
    recent = [e for e in events if now - _number(e[0]) <= 5.0]
    chars = sum(int(e[1]) for e in recent)
    live = None
    if recent:
        span = max(1.0, min(5.0, now - min(_number(e[0]) for e in recent)))
        live = chars / span * ratio
        if active.get("last_delta_at") and now - _number(active["last_delta_at"]) > 2.0:
            live = 0.0
    started = _number(active.get("started_at"), now)
    first = active.get("first_delta_at")
    return {
        "model": active.get("model"), "channel": active.get("channel"),
        "provider": active.get("provider"), "platform": active.get("platform"),
        "task": active.get("task") or "main", "started_at": started,
        "elapsed_s": max(0.0, now - started),
        "ttft_s": _number(first) - started if first else None,
        "deltas": int(active.get("deltas") or 0), "chars": int(active.get("chars") or 0),
        "estimated_tokens": round(int(active.get("chars") or 0) * ratio),
        "live_tps_estimate": live, "live_basis": "5s_stream_chars_calibrated",
    }


def session_summaries(raw_routes: dict) -> list[dict]:
    """Aggregate tokens by session, not by call; speed windows remain per-route."""
    groups: dict[str, dict] = {}
    for route_id, route in raw_routes.items():
        for record in route.get("history") or []:
            session_id = str(record.get("session_id") or "")
            key = f"{session_id or 'legacy'}|{route_id}"
            group = groups.setdefault(key, {
                "id": key,
                "session_id": session_id,
                "session_name": record.get("session_name") or
                                (f"Session {session_id[:12]}…" if session_id else "Legacy calls (no session ID)"),
                "session_channel": record.get("session_channel") or record.get("platform") or "unknown",
                "channel": route.get("channel"), "model": route.get("model"),
                "input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
                "output_tokens": 0, "reasoning_tokens": 0,
                "calls": 0, "errors": 0, "last_at": 0,
                "has_usage": False, "has_reasoning": False,
                "decode_output": 0, "decode_seconds": 0.0,
                "total_output": 0, "total_seconds": 0.0, "ttft_samples": [],
            })
            if record.get("session_name"):
                group["session_name"] = record["session_name"]
            if record.get("session_channel") or record.get("platform"):
                group["session_channel"] = record.get("session_channel") or record.get("platform")
            if record.get("input_tokens") is not None or record.get("cache_read_tokens") is not None:
                group["has_usage"] = True
            if record.get("reasoning_tokens") is not None:
                group["has_reasoning"] = True
            for field in ("input_tokens", "cache_read_tokens", "cache_write_tokens",
                          "output_tokens", "reasoning_tokens"):
                group[field] += int(record.get(field) or 0)
            group["calls"] += 1
            group["errors"] += int(bool(record.get("error")))
            group["last_at"] = max(group["last_at"], _number(record.get("ts")))
            if record.get("decode_tps") is not None and _number(record.get("stream_duration_s")) > 0:
                group["decode_output"] += int(record.get("output_tokens") or 0)
                group["decode_seconds"] += _number(record["stream_duration_s"])
            if record.get("total_tps") is not None and _number(record.get("duration_s")) > 0:
                group["total_output"] += int(record.get("output_tokens") or 0)
                group["total_seconds"] += _number(record["duration_s"])
            if record.get("ttft_s") is not None:
                group["ttft_samples"].append(float(record["ttft_s"]))
    result = []
    for group in groups.values():
        group["total_tokens"] = group["input_tokens"] + group["cache_read_tokens"] + group["output_tokens"]
        group["decode_tps"] = group["decode_output"] / group["decode_seconds"] if group["decode_seconds"] > 0 else None
        group["total_tps"] = group["total_output"] / group["total_seconds"] if group["total_seconds"] > 0 else None
        group["median_ttft_s"] = statistics.median(group["ttft_samples"]) if group["ttft_samples"] else None
        result.append(group)
    return sorted(result, key=lambda item: item["last_at"], reverse=True)


def public_snapshot(raw: dict, now: Optional[float] = None) -> dict:
    """Build the privacy-bounded API object from merged snapshots."""
    now = time.time() if now is None else now
    raw_routes = raw.get("routes") or {}
    active_by_route: dict[str, list[dict]] = {}
    for active in (raw.get("active") or {}).values():
        started = _number(active.get("started_at"))
        if started and now - started > 1800:
            continue
        key = f"{active.get('channel') or 'Other'}|{active.get('model') or 'unknown'}"
        ratio = _number((raw_routes.get(key) or {}).get("ratio"), 0.5)
        active_by_route.setdefault(key, []).append(_public_active(active, ratio, now))
    routes = []
    for key, route in raw_routes.items():
        history = route.get("history") or []
        recent = history[-10:]
        input_tokens = _token_sum(history, "input_tokens")
        cache_read = _token_sum(history, "cache_read_tokens")
        output = _token_sum(history, "output_tokens")
        reasoning = _token_sum(history, "reasoning_tokens")
        denominator = (input_tokens or 0) + (cache_read or 0)
        ttft = [float(r["ttft_s"]) for r in recent if r.get("ttft_s") is not None]
        routes.append({
            "id": key, "model": route.get("model"), "channel": route.get("channel"),
            "provider": route.get("provider"), "base_url": route.get("base_url"),
            "last": route.get("last"), "active": active_by_route.get(key, []),
            "avg_decode_tps": _weighted_rate(recent, "decode_tps", "stream_duration_s"),
            "avg_total_tps": _weighted_rate(recent, "total_tps", "duration_s"),
            "median_ttft_s": statistics.median(ttft) if ttft else None,
            "input_tokens": input_tokens, "cache_read_tokens": cache_read,
            "cache_write_tokens": _token_sum(history, "cache_write_tokens"),
            "output_tokens": output, "reasoning_tokens": reasoning,
            "cache_hit_pct": 100.0 * (cache_read or 0) / denominator if denominator > 0 else None,
            "reasoning_pct": 100.0 * (reasoning or 0) / output if reasoning is not None and output else None,
            "calls": len(history), "errors": sum(bool(r.get("error")) for r in history),
            "session_count": len({r.get("session_id") for r in history if r.get("session_id")}),
            "history": history[-20:],
        })
    routes.sort(key=lambda r: (not bool(r["active"]), str(r["channel"]), str(r["model"])))
    completed = [r for route in routes for r in route["history"] if r.get("decode_tps") is not None]
    completed.sort(key=lambda r: _number(r.get("ts")), reverse=True)
    return {
        "server_time": now, "collector_updated_at": raw.get("updated_at"), "routes": routes,
        "sessions": session_summaries(raw_routes),
        "active_count": sum(len(r["active"]) for r in routes),
        "latest_decode_tps": completed[0]["decode_tps"] if completed else None,
        "privacy": "timing, model/channel identity, session title/channel and counters; no prompt/response content or credentials",
        "live_note": "In-progress rates are five-second stream estimates; completed rates use provider usage.",
    }


_store: Optional[PlanDashboard] = None
_store_lock = threading.Lock()


def configure(ctx: Any) -> None:
    global _store
    data_dir = Path(getattr(ctx.state, "data_dir"))
    with _store_lock:
        _store = PlanDashboard(data_dir)


def current() -> Optional[PlanDashboard]:
    return _store


def on_pre_api(**event: Any) -> None:
    if _store is not None:
        _store.pre(event)


def on_post_api(**event: Any) -> None:
    if _store is not None:
        _store.post(event)


def on_api_error(**event: Any) -> None:
    if _store is not None:
        _store.error(event)


def on_stream_start(**event: Any) -> None:
    if _store is not None:
        _store.stream(event, "start")


def on_stream_delta(**event: Any) -> None:
    if _store is not None:
        _store.stream(event, "delta")


def on_stream_end(**event: Any) -> None:
    if _store is not None:
        _store.stream(event, "end")


def snapshot() -> dict:
    if _store is None:
        return public_snapshot({"routes": {}, "active": {}, "updated_at": None})
    return public_snapshot(_store._merged())


def status() -> dict:
    if _store is None:
        return {"configured": False, "writers": 0}
    raw = _store._merged()
    return {"configured": True, "writers": raw["writers"], "updated_at": raw["updated_at"]}


def _reset_for_tests() -> None:
    global _store
    with _store_lock:
        _store = None
