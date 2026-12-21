#!/usr/bin/env python3
"""Generate a privacy-preserving AI usage card from local CLI session logs."""

from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path


# Preserve the rounded aggregate published in 24f15dc. Older local logs have
# been removed and cannot reproduce that figure. Count only observable usage
# beyond that snapshot, without double-counting repeated Claude responses.
CARRIED_THROUGH = datetime.fromisoformat("2026-10-23T00:41:04+00:00").timestamp()
CARRIED_DATE = date(2026, 10, 23)
CARRIED_TOKEN_TOTAL = 70_760_000_000
CARRIED_DAY_COUNT = 661


def number(value: object) -> int:
    return int(value) if isinstance(value, (int, float)) else 0


def read_jsonl(path: Path):
    try:
        with path.open(encoding="utf-8", errors="ignore") as stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                    if isinstance(entry, dict):
                        yield entry
                except (json.JSONDecodeError, TypeError):
                    continue
    except OSError:
        return


def timestamp(value: object) -> float:
    if not isinstance(value, str):
        return 0
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return instant.timestamp() if instant.tzinfo else 0
    except ValueError:
        return 0


def collect_claude(root: Path, messages: dict) -> tuple[int, int, int]:
    for path in root.rglob("*.jsonl"):
        for entry in read_jsonl(path):
            message = entry.get("message")
            usage = message.get("usage") if isinstance(message, dict) else None
            if not isinstance(usage, dict):
                continue
            message_id = message.get("id")
            instant = timestamp(entry.get("timestamp"))
            if not isinstance(message_id, str) or not instant:
                continue
            values = [
                number(usage.get("input_tokens")),
                number(usage.get("output_tokens")),
                number(usage.get("cache_read_input_tokens")),
                number(usage.get("cache_creation_input_tokens")),
            ]
            if not any(values):
                continue
            # One API response can appear on several transcript lines, even
            # in different sessions. Keep its earliest timestamp and usage.
            old = messages.get(message_id)
            if old:
                instant = min(instant, old[0])
                values = max(values, old[1:], key=sum)
            messages[message_id] = [instant, *values]

    total = comparable_input = cache_read = 0
    for instant, fresh, output, cached, written in messages.values():
        if instant > CARRIED_THROUGH:
            total += fresh + output + cached + written
            comparable_input += fresh + cached + written
            cache_read += cached
    return total, comparable_input, cache_read


@dataclass
class CodexThread:
    created: float
    updated: float = 0
    total: int = 0
    before: tuple[int, int, int] | None = None
    after: tuple[int, int, int] | None = None

    def observe(self, instant: float, usage: dict) -> None:
        counts = (
            number(usage.get("input_tokens")) + number(usage.get("output_tokens")),
            number(usage.get("input_tokens")),
            number(usage.get("cached_input_tokens")),
        )
        self.total = max(self.total, counts[0])
        self.updated = max(self.updated, instant)
        if instant <= CARRIED_THROUGH:
            self.before = max(self.before or counts, counts)
        else:
            self.after = max(self.after or counts, counts)


def collect_codex(root: Path, state_db: Path, saved: dict) -> tuple[int, int, int]:
    threads: dict[str, CodexThread] = {}
    if state_db.is_file():
        # Desktop retains usage in SQLite even after the rollout is gone.
        with sqlite3.connect(state_db.resolve().as_uri() + "?mode=ro", uri=True) as db:
            for session_id, created, updated, total in db.execute(
                "SELECT id, created_at, updated_at, tokens_used FROM threads"
            ):
                threads[session_id] = CodexThread(created, updated, total)

    for directory in (root, root.parent / "archived_sessions"):
        for path in directory.rglob("*.jsonl"):
            thread = None
            for entry in read_jsonl(path):
                payload = entry.get("payload")
                if not isinstance(payload, dict):
                    continue
                if entry.get("type") == "session_meta":
                    session_id = payload.get("id")
                    created = timestamp(payload.get("timestamp") or entry.get("timestamp"))
                    if isinstance(session_id, str) and created:
                        thread = threads.setdefault(session_id, CodexThread(created))
                info = payload.get("info")
                usage = info.get("total_token_usage") if isinstance(info, dict) else None
                instant = timestamp(entry.get("timestamp"))
                if thread and isinstance(usage, dict) and instant:
                    thread.observe(instant, usage)

    for session_id, thread in threads.items():
        old = saved.get(session_id)
        baseline_known = True
        estimated_after_cutoff = None
        comparable_before = None
        if thread.created > CARRIED_THROUGH:
            baseline = 0
            comparable_before = (0, 0, 0)
        elif thread.before:
            baseline = thread.before[0]
            comparable_before = thread.before
        elif thread.updated and thread.updated <= CARRIED_THROUGH:
            baseline = thread.total
        else:
            # Split the first observed cumulative total at the historical
            # cutoff using the thread's average token rate over its lifetime.
            baseline_known = False
            baseline = old["baseline"] if old else thread.total
            if old and old.get("estimated_after_cutoff") is not None:
                estimated_after_cutoff = old["estimated_after_cutoff"]
            elif not (old and old["baseline_known"]) and thread.created < CARRIED_THROUGH < thread.updated:
                post_cutoff_fraction = (thread.updated - CARRIED_THROUGH) / (thread.updated - thread.created)
                estimated_after_cutoff = round(baseline * post_cutoff_fraction)
                baseline -= estimated_after_cutoff

        if old:
            if old["baseline_known"]:
                baseline = max(baseline, old["baseline"])
                baseline_known = True

        log_input = log_cached = 0
        if comparable_before is not None and thread.after:
            log_input = max(thread.after[1] - comparable_before[1], 0)
            log_cached = max(thread.after[2] - comparable_before[2], 0)
        saved[session_id] = {
            "baseline": baseline,
            "baseline_known": baseline_known,
            "estimated_after_cutoff": estimated_after_cutoff,
            "total": max(thread.total, old["total"] if old else 0),
            "log_input": max(log_input, old["log_input"] if old else 0),
            "log_cached": max(log_cached, old["log_cached"] if old else 0),
        }

    return (
        sum(max(thread["total"] - thread["baseline"], 0) for thread in saved.values()),
        sum(thread["log_input"] for thread in saved.values()),
        sum(thread["log_cached"] for thread in saved.values()),
    )


def save_ledger(path: Path, ledger: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep previously recorded metadata even when the CLI cleans up logs.
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False
    ) as stream:
        json.dump(ledger, stream, separators=(",", ":"))
        temporary = Path(stream.name)
    temporary.replace(path)


def compact(value: int) -> str:
    for divisor, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if value >= divisor:
            return f"{value / divisor:.2f}".rstrip("0").rstrip(".") + suffix
    return str(value)


def render(total: int, tracked_days: int, cache_reuse: float, updated: str) -> str:
    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 150" role="img" aria-labelledby="title desc">
  <title id="title">AI-assisted engineering activity</title>
  <desc id="desc">AI engineering usage through {updated}, showing historical and recorded token totals, including estimates based on average usage for incomplete records, days tracked and cache reuse from available logs. No prompts or source paths are published.</desc>
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#0A0D12"/>
      <stop offset="1" stop-color="#0F1520"/>
    </linearGradient>
    <pattern id="dots" width="24" height="24" patternUnits="userSpaceOnUse">
      <circle cx="1" cy="1" r="1" fill="#E6EDF3" fill-opacity=".045"/>
    </pattern>
  </defs>
  <rect width="1200" height="150" rx="16" fill="url(#bg)"/>
  <rect width="1200" height="150" rx="16" fill="url(#dots)"/>
  <rect x=".5" y=".5" width="1199" height="149" rx="15.5" fill="none" stroke="#E6EDF3" stroke-opacity=".08"/>

  <g font-family="ui-monospace,SFMono-Regular,'SF Mono',Menlo,Consolas,monospace">
    <text x="42" y="42" fill="#7DD3FC" font-size="12" letter-spacing="2">AI-ASSISTED ENGINEERING</text>
    <text x="42" y="66" fill="#5F6977" font-size="11">USAGE THROUGH {updated}</text>
    <text x="42" y="88" fill="#7D8590" font-size="9.5" letter-spacing=".7">CLAUDE CODE · CODEX · KIRO · ANTIGRAVITY</text>
    <text x="42" y="106" fill="#7D8590" font-size="9.5" letter-spacing=".7">CURSOR · GROK</text>
  </g>

  <g font-family="-apple-system,BlinkMacSystemFont,'Segoe UI','Helvetica Neue',sans-serif">
    <text x="460" y="64" text-anchor="middle" fill="#F0F3F6" font-size="28" font-weight="600">{compact(total)}</text>
    <text x="460" y="88" text-anchor="middle" fill="#6E7681" font-size="11" letter-spacing="1.4">TOKENS PROCESSED</text>
    <text x="715" y="64" text-anchor="middle" fill="#F0F3F6" font-size="28" font-weight="600">{tracked_days}</text>
    <text x="715" y="88" text-anchor="middle" fill="#6E7681" font-size="11" letter-spacing="1.4">DAYS TRACKED</text>
    <text x="970" y="64" text-anchor="middle" fill="#F0F3F6" font-size="28" font-weight="600">{cache_reuse:.1f}%</text>
    <text x="970" y="88" text-anchor="middle" fill="#6E7681" font-size="11" letter-spacing="1.4">CACHE REUSED (LOGS)</text>
  </g>

  <path d="M350 34V104M587 34V104M842 34V104" stroke="#E6EDF3" stroke-opacity=".08"/>
  <text x="1158" y="128" text-anchor="end" fill="#3D4654" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="10">recorded and estimated usage · aggregate metadata only</text>
</svg>
'''


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parents[2] / "assets" / "ai-usage.svg")
    parser.add_argument("--claude-root", type=Path, default=Path.home() / ".claude" / "projects")
    parser.add_argument("--codex-root", type=Path, default=Path.home() / ".codex" / "sessions")
    parser.add_argument("--codex-state", type=Path)
    parser.add_argument("--ledger", type=Path, default=Path(__file__).resolve().parents[2] / ".ai-usage-ledger.json")
    args = parser.parse_args()

    ledger = json.loads(args.ledger.read_text(encoding="utf-8")) if args.ledger.is_file() else {"claude": {}, "codex": {}}
    claude_total, claude_input, claude_cached = collect_claude(args.claude_root, ledger["claude"])
    codex_total, codex_input, codex_cached = collect_codex(
        args.codex_root, args.codex_state or args.codex_root.parent / "state_5.sqlite", ledger["codex"]
    )
    save_ledger(args.ledger, ledger)
    total = CARRIED_TOKEN_TOTAL + claude_total + codex_total
    display_days = CARRIED_DAY_COUNT + (date.today() - CARRIED_DATE).days
    comparable_input = claude_input + codex_input
    cache_reused = claude_cached + codex_cached
    cache_reuse = 100 * cache_reused / comparable_input if comparable_input else 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(render(total, display_days, cache_reuse, date.today().isoformat()), encoding="utf-8")
    print(
        f"Generated {args.output}: {compact(total)} tokens through {date.today()}, "
        f"{display_days} tracked days, {cache_reuse:.1f}% cache reused"
    )
    print(f"Usage since historical snapshot: Claude {claude_total:,}, Codex {codex_total:,}")
    unknown = [thread for thread in ledger["codex"].values() if not thread["baseline_known"]]
    if unknown:
        estimated = [thread["estimated_after_cutoff"] for thread in unknown if thread.get("estimated_after_cutoff") is not None]
        print(f"Estimated cutoff split for {len(estimated)} Codex threads: {sum(estimated):,} additional tokens")
        if len(estimated) < len(unknown):
            print(f"Codex threads still missing cutoff totals: {len(unknown) - len(estimated)}")


if __name__ == "__main__":
    main()
