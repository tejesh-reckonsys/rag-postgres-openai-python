"""Viewer verification: is each trace in Phoenix, Langfuse and Sentry (and with how many spans)?

Credentials are read from git-ignored files (``observability/.env``, ``demo/.env.local``) and are never printed.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Callable, Optional

import httpx

ROOT = Path(__file__).resolve().parent.parent
PHOENIX = "http://127.0.0.1:16006"
LANGFUSE = "http://127.0.0.1:3000"


def read_env(path: Path) -> dict[str, str]:
    """Parse a KEY=VALUE file; strips quotes and trailing ``  # comment`` (the generated .env has them)."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = re.sub(r"\s+#.*$", "", value).strip().strip('"').strip("'")
        out[key.strip()] = value
    return out


class Viewers:
    def __init__(self) -> None:
        self.obs = read_env(ROOT / "observability" / ".env")
        self.local = read_env(ROOT / "demo" / ".env.local")

    # --- Phoenix -------------------------------------------------------------------------------------
    def phoenix_counts(self, wanted: set[str]) -> dict[str, int]:
        # The admin secret works as a bearer token and keeps working after the UI password is changed.
        client = httpx.Client(base_url=PHOENIX, timeout=60, headers={"Authorization": f"Bearer {self.obs['PHOENIX_ADMIN_SECRET']}"})
        counts: dict[str, int] = {}
        cursor: Optional[str] = None
        while True:
            params = {"limit": 1000}
            if cursor:
                params["cursor"] = cursor
            body = client.get("/v1/projects/default/spans", params=params)
            body.raise_for_status()
            data = body.json()
            for s in data["data"]:
                tid = s["context"]["trace_id"]
                if tid in wanted:
                    counts[tid] = counts.get(tid, 0) + 1
            cursor = data.get("next_cursor")
            if not cursor:
                return counts

    # --- Langfuse ------------------------------------------------------------------------------------
    def langfuse_count(self, client: httpx.Client, trace_id: str) -> int:
        total, cursor = 0, None
        while True:
            params = {"traceId": trace_id, "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            r = client.get("/api/public/v2/observations", params=params)
            r.raise_for_status()
            body = r.json()
            total += len(body["data"])
            cursor = (body.get("meta") or {}).get("cursor")
            if not cursor:
                return total

    # --- Sentry --------------------------------------------------------------------------------------
    def sentry_count(self, client: httpx.Client, org: str, trace_id: str) -> int:
        r = client.get(
            f"/api/0/organizations/{org}/events/",
            params={"dataset": "spans", "query": f"trace:{trace_id}", "field": ["id"], "project": "-1", "statsPeriod": "24h", "per_page": 100},
        )
        r.raise_for_status()
        return len(r.json().get("data", []))

    def snapshot(self, wanted: dict[str, int]) -> dict[str, dict[str, Optional[int]]]:
        """{trace_id: {"phoenix": n, "langfuse": n, "sentry": n}}; None when a viewer could not be asked."""
        out: dict[str, dict[str, Optional[int]]] = {t: {"phoenix": 0, "langfuse": 0, "sentry": 0} for t in wanted}
        try:
            for t, n in self.phoenix_counts(set(wanted)).items():
                out[t]["phoenix"] = n
        except Exception as e:  # noqa: BLE001
            for t in out:
                out[t]["phoenix"] = None
            print(f"  (phoenix query failed: {type(e).__name__})")
        try:
            lf = httpx.Client(
                base_url=LANGFUSE,
                timeout=60,
                auth=(self.obs["LANGFUSE_INIT_PROJECT_PUBLIC_KEY"], self.obs["LANGFUSE_INIT_PROJECT_SECRET_KEY"]),
            )
            for t in wanted:
                out[t]["langfuse"] = self.langfuse_count(lf, t)
        except Exception as e:  # noqa: BLE001
            for t in out:
                out[t]["langfuse"] = None
            print(f"  (langfuse query failed: {type(e).__name__})")
        try:
            sc = httpx.Client(
                base_url=self.local["SENTRY_API_BASE"], timeout=60, headers={"Authorization": f"Bearer {self.local['SENTRY_AUTH_TOKEN']}"}
            )
            for t in wanted:
                out[t]["sentry"] = self.sentry_count(sc, self.local["SENTRY_ORG"], t)
        except Exception as e:  # noqa: BLE001
            for t in out:
                out[t]["sentry"] = None
            print(f"  (sentry query failed: {type(e).__name__})")
        return out

    def wait_for(self, wanted: dict[str, int], timeout: float = 240, interval: float = 15, log: Callable[[str], None] = print):
        """Poll until every trace has every span in every viewer, or ``timeout`` seconds pass."""
        deadline = time.time() + timeout
        while True:
            snap = self.snapshot(wanted)
            missing = sum(1 for t, n in wanted.items() for v in snap[t].values() if v is None or v < n)
            if missing == 0 or time.time() > deadline:
                return snap
            log(f"  waiting for viewers: {missing} (trace, viewer) pairs incomplete")
            time.sleep(interval)
