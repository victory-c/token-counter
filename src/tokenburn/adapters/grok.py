from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..config import expand
from ..models import Confidence, DateRange, UsageEvent
from ..util.dates import local_date, parse_iso
from ..util.hashing import event_id
from .base import DiscoveredSource, ProviderAdapter


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _float(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _bucket_start(row: dict) -> datetime | None:
    """Start of a row's time bucket: an ISO ``hour``, or ``local_date`` +
    ``local_hour`` in ``timezone`` (the format docs/grok-export.md writes)."""
    try:
        if row.get("hour"):
            return parse_iso(str(row["hour"]))
        if row.get("local_date"):
            d = date.fromisoformat(str(row["local_date"]))
            tz = ZoneInfo(str(row.get("timezone") or "UTC"))
            return datetime(d.year, d.month, d.day, _int(row.get("local_hour")), tzinfo=tz)
    except (ValueError, TypeError, KeyError, ZoneInfoNotFoundError):
        return None
    return None


class GrokAdapter(ProviderAdapter):
    """Grok / xAI usage exported from the grok.com dashboard (Usage page).

    Grok Bot and Grok Build run in xAI's cloud, so there is no local log. The
    dashboard's usage events are exported as time-bucket aggregates into
    ``~/.tokenburn/imports/grok/*.json`` (see docs/grok-export.md)::

        {"source": "grok.com/dashboard/usage", "rows": [
          {"local_date": "2026-12-04", "local_hour": 12,
           "timezone": "America/Los_Angeles", "product": "grok-bot",
           "model": "grok-bot-default", "usage_type": "included",
           "prompt": 1200, "completion": 300, "cache_write": 0, "cache_read": 9000,
           "cost_usd": 0.0, "requests": 4}]}

    A row may carry an ISO ``hour`` timestamp instead of the local fields.

    xAI meters prompt, cached-prompt, cache-write and completion tokens
    separately (they sum to the event total), so they map one to one.
    ``cost_usd`` is what xAI charged against credits; "included" usage from
    the subscription is 0. Ids come from the bucket's content, so a later
    export of the same hour replaces the earlier row instead of adding one.
    """

    id = "grok"
    display_name = "Grok (xAI)"

    def discover(self) -> list[DiscoveredSource]:
        p = expand(self.provider_config.import_dir or "~/.tokenburn/imports/grok")
        return [DiscoveredSource(provider=self.id, path=p, kind="manual_import_dir", exists=p.is_dir())]

    def parse(self, source: DiscoveredSource, range_: DateRange) -> Iterator[UsageEvent]:
        path = source.path
        if not path.exists():
            return
        files = sorted(path.glob("*.json")) if path.is_dir() else [path]
        # Later files win for the same bucket (newer exports are more complete).
        buckets: dict[str, tuple[dict, Path]] = {}
        for f in files:
            try:
                doc = json.loads(f.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            rows = doc.get("rows") if isinstance(doc, dict) else None
            for row in rows or []:
                if not isinstance(row, dict) or _bucket_start(row) is None:
                    continue
                key = "|".join(
                    [_bucket_start(row).isoformat()]
                    + [str(row.get(k) or "") for k in ("product", "model", "usage_type")]
                )
                buckets[key] = (row, f)
        tz = self.app_config.timezone
        for key, (row, f) in buckets.items():
            ts = _bucket_start(row)
            if ts is None:
                continue
            if not range_.start <= local_date(ts, tz) <= range_.end:
                continue
            prompt = _int(row.get("prompt"))
            completion = _int(row.get("completion"))
            cache_write = _int(row.get("cache_write"))
            cache_read = _int(row.get("cache_read"))
            cost = _float(row.get("cost_usd"))
            product = str(row.get("product") or "grok")
            yield UsageEvent(
                id=event_id("grok", *key.split("|")),
                provider=self.id,
                tool=product,
                model=row.get("model") or None,
                account_plan=str(row.get("usage_type") or "") or None,
                session_id=None,
                timestamp_start=ts,
                timezone=tz,
                input_tokens=prompt,
                output_tokens=completion,
                cache_creation_tokens=cache_write,
                cache_read_tokens=cache_read,
                total_tokens=prompt + completion + cache_write + cache_read,
                request_count=max(1, _int(row.get("requests"))),
                billed_cost_usd=cost,
                source_type="dashboard_export",
                source_path=str(f),
                source_parser="grok_dashboard_hourly",
                confidence=Confidence.EXACT_FROM_PROVIDER_LOG,
            )
