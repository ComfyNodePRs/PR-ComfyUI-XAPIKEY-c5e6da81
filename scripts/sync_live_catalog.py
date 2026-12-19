#!/usr/bin/env python3
"""
Live Catalog Scanner & Idempotent Propagator for X-APIKEY (Phương án A).

Pure Python 3.11 standard library (zero pip dependencies) so this exact file can run:
1. Centrally in MKT-free: `python hub/sync_xapikey_live.py --propagate`
2. Standalone inside public GitHub Actions: `python scripts/sync_live_catalog.py`

Queries 7 live public JSON endpoints on https://x-apikey.com (no API key required,
never parses SPA HTML /pricing or /llms.txt), masks third-party storefront strings,
verifies 0/45 banned phrases via Policy Guard before writing UTF-8 outputs, and
updates `<!-- LIVE_XAPIKEY_CATALOG_START --> ... <!-- LIVE_XAPIKEY_CATALOG_END -->`.

Idempotency guarantee:
Unless `--force` is passed, if `semantic_payload(new_snapshot) == semantic_payload(prev_snapshot)`
at a target destination, `synced_at` and `diff` are preserved and files on disk
(`live_snapshot.json`, `README.md`, `LIVE_CATALOG.md`) are not overwritten when unchanged.
"""

from __future__ import annotations

import argparse
import base64
import copy
import json
import re
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ORIGIN = "https://x-apikey.com"
API_BASE = "https://api.x-apikey.com/v1"

LIVE_ENDPOINTS: dict[str, str] = {
    "pricing": f"{ORIGIN}/api/pricing",
    "status": f"{ORIGIN}/api/status",
    "notice": f"{ORIGIN}/api/notice",
    "rankings": f"{ORIGIN}/api/rankings",
    "xvoice_capabilities": f"{ORIGIN}/api/xvoice/capabilities",
    "storefront_catalog": f"{ORIGIN}/storefront/api/catalog",
    "storefront_workflows": f"{ORIGIN}/storefront/api/workflows",
}

MARKER_START = "<!-- LIVE_XAPIKEY_CATALOG_START -->"
MARKER_END = "<!-- LIVE_XAPIKEY_CATALOG_END -->"

# Base64-encoded canonical 45 phrases fallback for standalone GitHub Actions execution
# when copied to `scripts/sync_live_catalog.py` outside the `hub` package.
_STANDALONE_PHRASES_B64 = (
    "WyJrZXkgY2jhuqF5IHRo4butIiwgImtleSBkw7luZyB0aOG7rSIsICJrZXkgdGVzdCIsICJjcmVkaXQgdGVzdCIs"
    "ICJ0ZXN0IG1p4buFbiBwaMOtIiwgImNyZWRpdCBtaeG7hW4gcGjDrSIsICJrZXkgbWnhu4VuIHBow60iLCAiZMO5"
    "bmcgdGjhu60iLCAiY2jhuqF5IHRo4butIiwgInThurduZyBrZXkiLCAidOG6t25nIGNyZWRpdCIsICJj4bqlcCBr"
    "ZXkgdGjhu60iLCAiZ8OzaSBkw7luZyB0aOG7rSIsICJ0w6BpIGtob+G6o24gZMO5bmcgdGjhu60iLCAiZnJlZSB0"
    "cmlhbCIsICJmcmVlIHRlc3QiLCAiZnJlZSBrZXkiLCAiZnJlZSBhcGkga2V5IiwgImZyZWUgc2FuZGJveCIsICJz"
    "YW5kYm94IGtleSIsICJ0ZXN0IGtleSIsICJ0cmlhbCBrZXkiLCAiZnJlZSBjcmVkaXQiLCAiZnJlZSBjcmVkaXRz"
    "IiwgInRlc3QgY3JlZGl0IiwgInRlc3QgY3JlZGl0cyIsICJwcmVsb2FkZWQga2V5IiwgInByZWxvYWRlZCBzYW5k"
    "Ym94IiwgInByZWxvYWRlZCB0ZXN0IiwgInRyaWFsIGFjY291bnQiLCAidHJpYWwgc2VhdCIsICJmcmVlIHN0YXJ0"
    "ZXIiLCAidGVzdCB0aOG7rSIsICJ4w6BpIHRo4butIiwgInRy4bqjaSBuZ2hp4buHbSBtaeG7hW4gcGjDrSIsICJ0"
    "cuG6o2kgbmdoaeG7h20gdGjhu60iLCAiZMO5bmcgbWnhu4VuIHBow60iLCAidMOgaSBraG/huqNuIHRlc3QiLCAi"
    "Z8OzaSB0ZXN0IiwgIm3DoyB0ZXN0IiwgInRyeSBpdCBmcmVlIiwgInRyeSBmb3IgZnJlZSIsICJ0cnkgdXMgZnJl"
    "ZSIsICJkZW1vIGtleSIsICJkZW1vIGFjY291bnQiXQ=="
)


def _load_policy_guard():
    """Import hub.policy_guard when in MKT-free, or build identical standalone functions."""
    script_dir = Path(__file__).resolve().parent
    project_root = script_dir.parent
    if (project_root / "hub" / "policy_guard.py").exists():
        if str(project_root) not in sys.path:
            sys.path.insert(0, str(project_root))
        from hub.policy_guard import (  # type: ignore[import-not-found]
            assert_policy_clean as _assert_clean,
            find_banned_phrases as _find_banned,
            mask_external_text as _mask_ext,
        )

        return _find_banned, _mask_ext, _assert_clean

    phrases: list[str] = json.loads(base64.b64decode(_STANDALONE_PHRASES_B64).decode("utf-8"))
    extra_inv_re = re.compile(r"[\u034f\u180e\u00ad\ufe00-\ufe0f\u2060-\u206f]")
    sep_pat = r"[\s\-_/.+|\\,:;~·•]+"
    ext_trial_re = re.compile(
        rf"(?<![^\W_])(?:offer{sep_pat}trial|đã{sep_pat}trial|trial)(?![^\W_])",
        flags=re.IGNORECASE | re.UNICODE,
    )

    def strip_inv(text: str | None) -> str:
        if not text or not isinstance(text, str):
            return ""
        cleaned = extra_inv_re.sub("", text)
        return "".join(ch for ch in cleaned if unicodedata.category(ch) != "Cf")

    def norm_scan(text: str | None, form: str = "NFC") -> str:
        if not text or not isinstance(text, str):
            return ""
        cleaned = strip_inv(text)
        normalized = strip_inv(unicodedata.normalize(form, cleaned))
        return normalized.replace("Đ", "đ").lower()

    def compile_pat(phrase: str, form: str) -> re.Pattern[str]:
        np = norm_scan(phrase, form=form)
        toks = [t for t in re.split(sep_pat, np) if t]
        joined = sep_pat.join(re.escape(t) for t in toks)
        return re.compile(rf"(?<![^\W_]){joined}(?![^\W_])", flags=re.IGNORECASE | re.UNICODE)

    compiled = [(p, compile_pat(p, "NFC"), compile_pat(p, "NFD")) for p in phrases]
    compiled_longest = sorted(compiled, key=lambda item: len(item[0]), reverse=True)

    def find_banned(text: str | None) -> list[str]:
        if not text or not isinstance(text, str):
            return []
        t_nfc = norm_scan(text, "NFC")
        t_nfd = norm_scan(text, "NFD")
        return [p for p, p_nfc, p_nfd in compiled if p_nfc.search(t_nfc) or p_nfd.search(t_nfd)]

    def mask_ext(text: str | None) -> str:
        if not text or not isinstance(text, str):
            return ""
        res = strip_inv(unicodedata.normalize("NFC", strip_inv(text)))
        for _, p_nfc, _ in compiled_longest:
            res = p_nfc.sub("[paid-offer]", res)
        if find_banned(res):
            res_nfd = strip_inv(unicodedata.normalize("NFD", res))
            for _, _, p_nfd in compiled_longest:
                res_nfd = p_nfd.sub("[paid-offer]", res_nfd)
            res = unicodedata.normalize("NFC", res_nfd)
        return ext_trial_re.sub("[paid-offer]", res)

    def assert_clean(text: str, label: str = "") -> None:
        violations = find_banned(text)
        if violations:
            ctx = f" in {label}" if label else ""
            joined = ", ".join(repr(v) for v in violations)
            raise ValueError(
                f"Policy violation{ctx}: found {len(violations)} banned phrase(s): [{joined}]"
            )

    return find_banned, mask_ext, assert_clean


find_banned_phrases, mask_external_text, assert_policy_clean = _load_policy_guard()


def fetch_json(url: str, timeout: int = 25, retries: int = 3) -> Any:
    """Fetch JSON from a live public endpoint using Python stdlib urllib + ssl."""
    ctx = ssl.create_default_context()
    headers = {
        "Accept": "application/json",
        "User-Agent": "xapikey-live-catalog-sync/1.1 (+https://x-apikey.com)",
    }
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
                raw_bytes = resp.read()
                return json.loads(raw_bytes.decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise RuntimeError(f"Failed to fetch live JSON from {url}: {last_err}")


def classify_model_category(raw_model: dict[str, Any]) -> str:
    """Classify an active model from /api/pricing into chat, image, embedding, or decision."""
    modality = str(raw_model.get("modality") or "").strip().lower()
    model_type = str(raw_model.get("model_type") or "").strip().lower()
    tags_raw = str(raw_model.get("tags") or "").strip().lower()
    tags = {t.strip() for t in tags_raw.split(",") if t.strip()}
    ep_types = {str(ep).strip().lower() for ep in (raw_model.get("supported_endpoint_types") or [])}

    if modality in {"decision", "decisions"} or model_type.startswith("decision") or "systemone" in ep_types:
        return "decision"
    if modality == "image" or "image" in tags or "image-generation" in ep_types:
        return "image"
    if modality == "embedding" or "embedding" in tags or "embeddings" in ep_types:
        return "embedding"
    return "chat"


def select_representative_skus(products: list[dict[str, Any]], limit: int = 15) -> list[dict[str, Any]]:
    """
    Pick up to `limit` representative in-stock storefront SKUs across distinct categories
    with strict deterministic ordering, running `mask_external_text()` on every string field.
    """
    valid_products = [p for p in products if isinstance(p, dict)]
    in_stock = [p for p in valid_products if p.get("inStock", True)]
    raw_pool = in_stock if in_stock else valid_products

    # Deterministic sort by (category, id, name) so upstream ordering jitter never mutates output
    pool = sorted(
        raw_pool,
        key=lambda p: (
            str(p.get("category") or "other").strip(),
            str(p.get("publicId") or p.get("id") or "").strip(),
            str(p.get("name") or "").strip(),
        ),
    )

    selected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_categories: set[str] = set()

    # Pass 1: diversify across named non-'other' categories first
    for prod in pool:
        if len(selected) >= limit:
            break
        cat = str(prod.get("category") or "other").strip()
        pid = str(prod.get("publicId") or prod.get("id") or "")
        if cat != "other" and cat not in seen_categories and pid not in seen_ids:
            seen_categories.add(cat)
            seen_ids.add(pid)
            selected.append(prod)

    # Pass 2: fill remaining slots deterministically
    for prod in pool:
        if len(selected) >= limit:
            break
        pid = str(prod.get("publicId") or prod.get("id") or "")
        if pid not in seen_ids:
            seen_ids.add(pid)
            selected.append(prod)

    sanitized: list[dict[str, Any]] = []
    for prod in selected:
        price_vnd = prod.get("sellPrice") if prod.get("sellPrice") is not None else prod.get("price", 0)
        sanitized.append(
            {
                "id": mask_external_text(str(prod.get("publicId") or prod.get("id") or "")),
                "name": mask_external_text(str(prod.get("name") or "")),
                "description": mask_external_text(str(prod.get("description") or "")),
                "category": mask_external_text(str(prod.get("category") or "other")),
                "category_name": mask_external_text(str(prod.get("categoryName") or "")),
                "price_vnd": price_vnd,
                "price_credit": prod.get("priceCredit"),
                "in_stock": bool(prod.get("inStock", True)),
            }
        )
    return sanitized


def compute_snapshot_diff(
    previous: dict[str, Any] | None,
    new_models: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare new active models and VND prices against an existing snapshot if available."""
    if not previous or not isinstance(previous.get("models"), list):
        return {
            "added_models": [],
            "removed_models": [],
            "price_changes": [],
        }

    old_by_id: dict[str, dict[str, Any]] = {
        str(m["id"]): m for m in previous["models"] if isinstance(m, dict) and "id" in m
    }
    new_by_id: dict[str, dict[str, Any]] = {str(m["id"]): m for m in new_models}

    added = sorted(set(new_by_id.keys()) - set(old_by_id.keys()))
    removed = sorted(set(old_by_id.keys()) - set(new_by_id.keys()))

    price_fields = (
        "input_vnd_per_million",
        "output_vnd_per_million",
        "cache_read_vnd_per_million",
        "per_request_vnd",
    )
    price_changes: list[dict[str, Any]] = []
    for model_id in sorted(set(new_by_id.keys()) & set(old_by_id.keys())):
        old_m = old_by_id[model_id]
        new_m = new_by_id[model_id]
        for field in price_fields:
            old_val = old_m.get(field)
            new_val = new_m.get(field)
            if old_val != new_val:
                price_changes.append(
                    {
                        "id": model_id,
                        "field": field,
                        "old": old_val,
                        "new": new_val,
                    }
                )

    return {
        "added_models": added,
        "removed_models": removed,
        "price_changes": price_changes,
    }


def semantic_payload(snapshot: dict[str, Any] | None) -> dict[str, Any] | None:
    """
    Extract core AI Gateway catalog configuration for idempotency comparison:
    `origin`, `api_base`, `rates`, `pricing_policy`, `models` (sorted by `id`),
    `summary`, `xvoice`, and `comfyui`.
    Excludes ephemeral fields (`synced_at`, `diff`, `rankings`, `system_notice`)
    and minor B2B retail storefront SKU inventory fluctuations.
    """
    if not isinstance(snapshot, dict):
        return None

    raw_models = snapshot.get("models")
    sorted_models = (
        sorted(
            [m for m in raw_models if isinstance(m, dict)],
            key=lambda item: str(item.get("id") or ""),
        )
        if isinstance(raw_models, list)
        else []
    )

    xvoice = snapshot.get("xvoice") if isinstance(snapshot.get("xvoice"), dict) else {}
    xvoice_norm = dict(xvoice)
    if isinstance(xvoice_norm.get("enabled_features"), list):
        xvoice_norm["enabled_features"] = sorted(str(x) for x in xvoice_norm["enabled_features"])

    return {
        "origin": snapshot.get("origin"),
        "api_base": snapshot.get("api_base"),
        "rates": snapshot.get("rates"),
        "pricing_policy": snapshot.get("pricing_policy"),
        "models": sorted_models,
        "summary": snapshot.get("summary"),
        "xvoice": xvoice_norm,
        "comfyui": snapshot.get("comfyui"),
    }


STOREFRONT_SKU_REWRITE_THRESHOLD = 50


def reconcile_snapshot_with_previous(
    fresh_snapshot: dict[str, Any],
    previous_snapshot: dict[str, Any] | None,
    force: bool = False,
) -> tuple[dict[str, Any], bool]:
    """
    Reconcile `fresh_snapshot` against `previous_snapshot` at a destination:
    - Rewrites only when `force` is True, core AI Gateway payload changed, or
      `storefront.total_skus` shifted by >= 50 SKUs.
    - Otherwise returns a deep copy of `previous_snapshot` so output JSON & README
      remain 100% byte-for-byte identical across scheduled 6h runs.
    """
    candidate = copy.deepcopy(fresh_snapshot)
    candidate["diff"] = compute_snapshot_diff(previous_snapshot, candidate.get("models") or [])

    if not force and isinstance(previous_snapshot, dict):
        core_unchanged = semantic_payload(candidate) == semantic_payload(previous_snapshot)
        new_skus = int(((candidate.get("storefront") or {}).get("total_skus")) or 0)
        prev_skus = int(((previous_snapshot.get("storefront") or {}).get("total_skus")) or 0)
        sku_shift_minor = prev_skus > 0 and abs(new_skus - prev_skus) < STOREFRONT_SKU_REWRITE_THRESHOLD

        if core_unchanged and sku_shift_minor:
            return copy.deepcopy(previous_snapshot), False

    return candidate, True


def load_json_if_exists(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def write_text_if_changed(path: Path, content: str) -> bool:
    """Write UTF-8 LF text only if file does not exist or content actually differs."""
    if path.exists():
        try:
            if path.read_text(encoding="utf-8") == content:
                return False
        except Exception:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return True


def build_live_snapshot(previous_snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """Query all 7 public JSON endpoints on x-apikey.com and normalize into a clean snapshot."""
    raw_payloads = {name: fetch_json(url) for name, url in LIVE_ENDPOINTS.items()}

    pricing_payload = raw_payloads["pricing"]
    status_payload = raw_payloads["status"]
    notice_payload = raw_payloads["notice"]
    rankings_payload = raw_payloads["rankings"]
    xvoice_payload = raw_payloads["xvoice_capabilities"]
    catalog_payload = raw_payloads["storefront_catalog"]
    workflows_payload = raw_payloads["storefront_workflows"]

    status_data = status_payload.get("data") if isinstance(status_payload, dict) else {}
    if not isinstance(status_data, dict):
        status_data = {}

    credit_vnd = 1000
    raw_rate = float(status_data.get("usd_exchange_rate") or status_data.get("price") or 0)
    # x-apikey.com switched /api/status display_currency to USD (usd_exchange_rate == 1) on 2026-12-11;
    # keep 26,000 VND/USD as the VND conversion reference when the API reports 1.
    vnd_per_usd = raw_rate if raw_rate > 100 else 26000.0
    usd_rate_num: int | float = int(vnd_per_usd) if vnd_per_usd.is_integer() else vnd_per_usd

    raw_usdt = status_data.get("usdt_vnd_rate") or status_data.get("usdt_exchange_rate") or 25000
    usdt_val = float(raw_usdt)
    usdt_rate_num: int | float = int(usdt_val) if usdt_val.is_integer() else usdt_val

    vendors_map: dict[int, str] = {}
    for v in pricing_payload.get("vendors") or []:
        if isinstance(v, dict) and "id" in v and "name" in v:
            vendors_map[int(v["id"])] = mask_external_text(str(v["name"]))

    raw_models = pricing_payload.get("data") or []
    models: list[dict[str, Any]] = []

    for rm in sorted(raw_models, key=lambda item: str(item.get("model_name") or "")):
        model_id = str(rm.get("model_name") or "").strip()
        if not model_id:
            continue

        category = classify_model_category(rm)
        vendor_id = rm.get("vendor_id")
        vendor_name = vendors_map.get(int(vendor_id), "Unknown") if vendor_id is not None else "Unknown"
        quota_type = int(rm.get("quota_type") or 0)
        ep_types = [str(x) for x in (rm.get("supported_endpoint_types") or [])]
        ep_paths = [str(x) for x in (rm.get("supported_endpoints") or [])]
        context_length = rm.get("context_length")
        is_4k = "4k" in model_id.lower()

        entry: dict[str, Any] = {
            "id": model_id,
            "category": category,
            "vendor": vendor_name,
            "supported_endpoint_types": ep_types,
            "supported_endpoints": ep_paths,
            "context_length": int(context_length) if isinstance(context_length, (int, float)) else None,
            "quota_type": quota_type,
            "is_4k": is_4k,
        }

        if quota_type == 1:
            if rm.get("image_usd_per_call") is not None:
                per_req_usd = float(rm["image_usd_per_call"])
            elif rm.get("image_vnd_per_call") is not None:
                per_req_usd = float(rm["image_vnd_per_call"]) / vnd_per_usd
            elif raw_rate <= 100 and rm.get("model_price") is not None:
                per_req_usd = float(rm["model_price"])
            else:
                per_req_usd = float(rm.get("model_price") or 0) / vnd_per_usd

            if rm.get("image_vnd_per_call") is not None:
                per_req_vnd = float(rm["image_vnd_per_call"])
            else:
                per_req_vnd = round(per_req_usd * vnd_per_usd)

            per_req_vnd_clean: int | float = int(per_req_vnd) if float(per_req_vnd).is_integer() else per_req_vnd
            entry["per_request_vnd"] = per_req_vnd_clean
            entry["per_request_usd"] = round(per_req_usd, 4)
        else:
            if rm.get("input_usd_per_million") is not None:
                in_usd = float(rm["input_usd_per_million"])
                out_usd = float(rm.get("output_usd_per_million") or 0)
                cache_usd = float(rm.get("cache_read_usd_per_million") or 0)
                in_vnd = float(rm["input_vnd_per_million"]) if rm.get("input_vnd_per_million") is not None else round(in_usd * vnd_per_usd)
                out_vnd = float(rm["output_vnd_per_million"]) if rm.get("output_vnd_per_million") is not None else round(out_usd * vnd_per_usd)
                cache_vnd = float(rm["cache_read_vnd_per_million"]) if rm.get("cache_read_vnd_per_million") is not None else round(cache_usd * vnd_per_usd)
            else:
                in_vnd = float(rm.get("input_vnd_per_million") or 0)
                out_vnd = float(rm.get("output_vnd_per_million") or 0)
                cache_vnd = float(rm.get("cache_read_vnd_per_million") or 0)
                in_usd = in_vnd / vnd_per_usd
                out_usd = out_vnd / vnd_per_usd
                cache_usd = cache_vnd / vnd_per_usd

            entry["input_vnd_per_million"] = int(in_vnd) if float(in_vnd).is_integer() else in_vnd
            entry["output_vnd_per_million"] = int(out_vnd) if float(out_vnd).is_integer() else out_vnd
            entry["cache_read_vnd_per_million"] = int(cache_vnd) if float(cache_vnd).is_integer() else cache_vnd

            entry["input_usd_per_million"] = round(in_usd, 4)
            entry["output_usd_per_million"] = round(out_usd, 4)
            entry["cache_read_usd_per_million"] = round(cache_usd, 4)

        models.append(entry)

    chat_models = [m["id"] for m in models if m["category"] == "chat"]
    image_models = [m["id"] for m in models if m["category"] == "image"]
    embedding_models = [m["id"] for m in models if m["category"] == "embedding"]
    decision_models = [m["id"] for m in models if m["category"] == "decision"]

    chat_objs = [m for m in models if m["category"] == "chat"]
    recommended_chat = None
    if chat_objs:
        cheapest_chat = min(
            chat_objs,
            key=lambda m: (
                float(m.get("input_usd_per_million") or 1e12),
                float(m.get("output_usd_per_million") or 1e12),
                str(m["id"]),
            ),
        )
        recommended_chat = cheapest_chat["id"]

    image_4k_objs = [m for m in models if m["category"] == "image" and m.get("is_4k")]
    image_objs = [m for m in models if m["category"] == "image"]
    recommended_image_4k = None
    if image_4k_objs:
        recommended_image_4k = min(
            image_4k_objs,
            key=lambda m: (float(m.get("per_request_usd") or 1e12), str(m["id"])),
        )["id"]
    elif image_objs:
        recommended_image_4k = min(
            image_objs,
            key=lambda m: (float(m.get("per_request_usd") or 1e12), str(m["id"])),
        )["id"]

    # Rankings (top 10)
    rankings_data = rankings_payload.get("data") if isinstance(rankings_payload, dict) else {}
    raw_ranked_models = rankings_data.get("models") if isinstance(rankings_data, dict) else []
    top_rankings: list[dict[str, Any]] = []
    for item in (raw_ranked_models or [])[:10]:
        if isinstance(item, dict) and item.get("model_name"):
            top_rankings.append(
                {
                    "rank": item.get("rank"),
                    "model_name": mask_external_text(str(item.get("model_name") or "")),
                    "vendor": mask_external_text(str(item.get("vendor") or "")),
                    "share": item.get("share"),
                    "total_tokens": item.get("total_tokens"),
                }
            )

    # Notice (masked via mask_external_text)
    raw_notice_str = ""
    if isinstance(notice_payload, dict) and isinstance(notice_payload.get("data"), str):
        raw_notice_str = notice_payload["data"].strip()
    masked_notice = mask_external_text(raw_notice_str)

    # XVoice capabilities
    xvoice_features_raw = xvoice_payload.get("features") if isinstance(xvoice_payload, dict) else {}
    enabled_xvoice_features = sorted(
        str(k) for k, val in (xvoice_features_raw or {}).items() if val is True
    )

    # ComfyUI workflows
    workflow_products = workflows_payload.get("products") if isinstance(workflows_payload, dict) else []
    workflow_count = len(workflow_products) if isinstance(workflow_products, list) else 0

    # Storefront catalog (all strings masked via mask_external_text)
    catalog_products = catalog_payload.get("products") if isinstance(catalog_payload, dict) else []
    if not isinstance(catalog_products, list):
        catalog_products = []

    cat_counter: Counter[str] = Counter()
    for prod in catalog_products:
        if isinstance(prod, dict):
            cat_key = mask_external_text(str(prod.get("category") or "other").strip() or "other")
            cat_counter[cat_key] += 1

    sorted_categories = dict(sorted(cat_counter.items(), key=lambda kv: (-kv[1], kv[0])))
    sample_skus = select_representative_skus(catalog_products, limit=15)

    diff = compute_snapshot_diff(previous_snapshot, models)
    synced_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    snapshot: dict[str, Any] = {
        "synced_at": synced_at,
        "origin": ORIGIN,
        "api_base": API_BASE,
        "endpoints_queried": list(LIVE_ENDPOINTS.values()),
        "rates": {
            "credit_vnd": credit_vnd,
            "usd_exchange_rate": usd_rate_num,
            "usdt_vnd_rate": usdt_rate_num,
        },
        "pricing_policy": {
            "model": "Self-serve Pay-As-You-Go",
            "minimum_topup": "~$1 USD",
            "credit_value": "1 credit = 1,000 VND",
            "monthly_lock_in": False,
            "auto_refund_on_upstream_failure": True,
            "summary": (
                "Self-serve Pay-As-You-Go starting from ~$1 USD (1 credit = 1,000 VND), "
                "no monthly lock-in, 100% auto-refund on upstream failure."
            ),
        },
        "models": models,
        "summary": {
            "total_models": len(models),
            "chat_models": chat_models,
            "image_models": image_models,
            "embedding_models": embedding_models,
            "decision_models": decision_models,
            "recommended_chat_model": recommended_chat,
            "recommended_image_4k_model": recommended_image_4k,
        },
        "xvoice": {
            "tier": mask_external_text(str(xvoice_payload.get("tier") or "studio")),
            "usd_per_credit": xvoice_payload.get("usd_per_credit") if isinstance(xvoice_payload, dict) else None,
            "vnd_per_credit": (
                xvoice_payload.get("vnd_per_credit")
                if isinstance(xvoice_payload, dict) and xvoice_payload.get("vnd_per_credit") is not None
                else (
                    round(float(xvoice_payload["usd_per_credit"]) * vnd_per_usd, 2)
                    if isinstance(xvoice_payload, dict) and xvoice_payload.get("usd_per_credit") is not None
                    else None
                )
            ),
            "tts_endpoint": f"{ORIGIN}/api/xvoice/tts",
            "enabled_features": enabled_xvoice_features,
        },
        "comfyui": {
            "proxy_endpoint": f"{API_BASE}/xcomfy",
            "workflow_sku_count": workflow_count,
        },
        "storefront": {
            "total_skus": len(catalog_products),
            "categories": sorted_categories,
            "sample_skus": sample_skus,
        },
        "rankings": top_rankings,
        "system_notice": masked_notice,
        "diff": diff,
    }
    return snapshot


def render_catalog_block_inner(snapshot: dict[str, Any]) -> str:
    """Render the clean Markdown catalog table injected inside README markers and LIVE_CATALOG.md."""
    summary = snapshot["summary"]
    rates = snapshot["rates"]
    policy = snapshot["pricing_policy"]
    xvoice = snapshot["xvoice"]
    comfy = snapshot["comfyui"]
    store = snapshot["storefront"]

    lines: list[str] = [
        f"**Live Sync (UTC):** `{snapshot['synced_at']}` · **Gateway Base URL:** `{snapshot['api_base']}`  ",
        f"**Billing Policy:** {policy['summary']}  ",
        f"**Exchange Reference:** `1 credit = {rates['credit_vnd']:,} VND` · `1 USD ≈ {rates['usd_exchange_rate']:,} VND`  ",
        "**Daily Free Token:** Daily check-in at https://x-apikey.com/free-token unlocks quota for `deepseek-v4.1-flash-1017` & `hy4-flash` (100 requests/day, 3,000,000 tokens/model/day, resets 00:00 UTC+7; invite bonus +50 requests and +2,000,000 tokens per successful invite).",
        "",
        "### Active Token-Metered Models (Chat / Embedding / Decision)",
        "",
        "| Model ID | Category | Vendor | Context | Input ($/1M) | Output ($/1M) | Cache Read ($/1M) | Input (VND/1M) | Output (VND/1M) |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    token_models = [m for m in snapshot["models"] if m.get("quota_type", 0) == 0]
    image_models = [m for m in snapshot["models"] if m.get("quota_type", 0) == 1]

    for m in token_models:
        ctx_val = m.get("context_length")
        ctx_str = f"{ctx_val:,}" if isinstance(ctx_val, int) and ctx_val > 0 else "-"
        in_usd = f"${m.get('input_usd_per_million', 0):.4f}"
        out_usd = f"${m.get('output_usd_per_million', 0):.4f}"
        cache_usd = f"${m.get('cache_read_usd_per_million', 0):.4f}"
        in_vnd = f"{m.get('input_vnd_per_million', 0):,}"
        out_vnd = f"{m.get('output_vnd_per_million', 0):,}"
        lines.append(
            f"| `{m['id']}` | {m['category']} | {m['vendor']} | {ctx_str} | "
            f"{in_usd} | {out_usd} | {cache_usd} | {in_vnd} | {out_vnd} |"
        )

    if image_models:
        lines.extend(
            [
                "",
                "### Active Per-Request Image Models",
                "",
                "| Model ID | Vendor | 4K | Price ($/req) | Price (VND/req) |",
                "| :--- | :--- | :---: | ---: | ---: |",
            ]
        )
        for m in image_models:
            flag_4k = "Yes" if m.get("is_4k") else "Standard"
            req_usd = f"${m.get('per_request_usd', 0):.4f}"
            req_vnd = f"{m.get('per_request_vnd', 0):,}"
            lines.append(
                f"| `{m['id']}` | {m['vendor']} | {flag_4k} | {req_usd} | {req_vnd} |"
            )

    xvoice_rate = (
        f"${float(xvoice['usd_per_credit']):.6f}/credit (~{xvoice['vnd_per_credit']} VND/credit)"
        if xvoice.get("usd_per_credit") is not None and xvoice.get("vnd_per_credit") is not None
        else f"{xvoice.get('vnd_per_credit')} VND/credit"
    )
    features_preview = ", ".join(f"`{f}`" for f in xvoice.get("enabled_features", []))
    lines.extend(
        [
            "",
            "### Unified Multimodal Capabilities",
            "",
            f"- **Total Active Models:** `{summary['total_models']}` "
            f"(Recommended low-cost chat: `{summary['recommended_chat_model']}`, "
            f"4K image: `{summary['recommended_image_4k_model']}`)",
            f"- **XVoice Studio (`{xvoice['tier']}` tier):** `{xvoice_rate}` "
            f"at `{xvoice['tts_endpoint']}` — enabled: {features_preview}",
            f"- **ComfyUI Cloud Proxy:** `{comfy['proxy_endpoint']}` "
            f"(`{comfy['workflow_sku_count']}` workflow bundles)",
            f"- **Digital Storefront:** `{store['total_skus']}` active SKUs across `{len(store['categories'])}` categories",
        ]
    )
    return "\n".join(lines)


def render_full_catalog_markdown(snapshot: dict[str, Any]) -> str:
    """Render standalone `data/LIVE_CATALOG.md`."""
    inner = render_catalog_block_inner(snapshot)
    return "\n".join(
        [
            "# X-APIKEY Live Public Model & Pricing Catalog",
            "",
            MARKER_START,
            inner,
            MARKER_END,
            "",
        ]
    )


def update_readme_catalog_block(readme_path: Path, inner_markdown: str) -> bool:
    """Replace content between LIVE_XAPIKEY_CATALOG_START and END markers only if changed."""
    if not readme_path.exists():
        return False
    original = readme_path.read_text(encoding="utf-8")
    start_idx = original.find(MARKER_START)
    end_idx = original.find(MARKER_END)
    if start_idx == -1 or end_idx == -1 or end_idx < start_idx:
        return False

    replacement_block = f"{MARKER_START}\n{inner_markdown}\n{MARKER_END}"
    assert_policy_clean(replacement_block, label=f"{readme_path}#catalog_block")

    updated = (
        original[:start_idx]
        + replacement_block
        + original[end_idx + len(MARKER_END) :]
    )
    assert_policy_clean(updated, label=str(readme_path))
    if updated != original:
        readme_path.write_text(updated, encoding="utf-8", newline="\n")
        return True
    return False


def resolve_default_paths() -> tuple[Path, Path | None, Path | None, Path | None, Path | None]:
    """
    Detect execution layout:
    - Central hub (`MKT-free/hub/sync_xapikey_live.py`) -> writes `data/xapikey_live_snapshot.json`
      and `data/LIVE_CATALOG.md`, with `repos/` available for `--propagate`.
    - Standalone public repo (`<repo>/scripts/sync_live_catalog.py`) -> writes
      `<repo>/catalog/live_snapshot.json` (plus `<repo>/src/x_apikey_mcp/live_snapshot.json` if present)
      and updates `<repo>/README.md`.
    """
    script_dir = Path(__file__).resolve().parent
    parent_dir = script_dir.parent

    if script_dir.name == "scripts" and not (parent_dir / "hub" / "policy_guard.py").exists():
        json_out = parent_dir / "catalog" / "live_snapshot.json"
        pkg_mirror = parent_dir / "src" / "x_apikey_mcp" / "live_snapshot.json"
        mirror_out = pkg_mirror if pkg_mirror.exists() else None
        md_out = None
        readme_target = parent_dir / "README.md"
        repos_root = None
        return json_out, mirror_out, md_out, readme_target, repos_root

    json_out = parent_dir / "data" / "xapikey_live_snapshot.json"
    md_out = parent_dir / "data" / "LIVE_CATALOG.md"
    readme_target = None
    repos_root = parent_dir / "repos"
    return json_out, None, md_out, readme_target, repos_root


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync live public model pricing and capabilities from https://x-apikey.com"
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Destination path for normalized live JSON snapshot.",
    )
    parser.add_argument(
        "--markdown-out",
        type=Path,
        default=None,
        help="Optional destination path for standalone LIVE_CATALOG.md.",
    )
    parser.add_argument(
        "--readme",
        type=Path,
        default=None,
        help="Optional README.md path to update LIVE_XAPIKEY_CATALOG markers.",
    )
    parser.add_argument(
        "--propagate",
        action="store_true",
        help="Propagate live snapshot to repos/*/catalog/live_snapshot.json and repos/*/README.md.",
    )
    parser.add_argument(
        "--repos-root",
        type=Path,
        default=None,
        help="Root directory containing target repositories for --propagate (default: ROOT/repos).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force timestamp refresh and file rewrite even when live catalog is semantically unchanged.",
    )
    args = parser.parse_args(argv)

    default_json, default_mirror, default_md, default_readme, default_repos_root = resolve_default_paths()
    repos_root: Path | None = (
        args.repos_root.resolve()
        if args.repos_root is not None
        else (default_repos_root.resolve() if default_repos_root is not None else None)
    )
    out_path: Path = (args.out or default_json).resolve()
    mirror_path: Path | None = (
        default_mirror.resolve() if (args.out is None and default_mirror is not None) else None
    )
    md_path: Path | None = (
        args.markdown_out.resolve()
        if args.markdown_out is not None
        else (default_md.resolve() if (args.out is None and default_md is not None) else None)
    )
    readme_path: Path | None = (
        args.readme.resolve()
        if args.readme is not None
        else (default_readme.resolve() if default_readme is not None else None)
    )

    previous_snapshot = load_json_if_exists(out_path)
    fresh_snapshot = build_live_snapshot(previous_snapshot=previous_snapshot)
    effective_snapshot, primary_changed = reconcile_snapshot_with_previous(
        fresh_snapshot,
        previous_snapshot,
        force=args.force,
    )

    json_text = json.dumps(effective_snapshot, ensure_ascii=False, indent=2) + "\n"
    inner_md = render_catalog_block_inner(effective_snapshot)
    full_md = render_full_catalog_markdown(effective_snapshot)

    # Mandatory Policy Guard assertions BEFORE touching disk
    assert_policy_clean(json_text, label=str(out_path))
    assert_policy_clean(full_md, label="LIVE_CATALOG.md")

    wrote_json = write_text_if_changed(out_path, json_text)
    if mirror_path is not None and mirror_path.exists():
        write_text_if_changed(mirror_path, json_text)

    wrote_md = False
    if md_path is not None:
        wrote_md = write_text_if_changed(md_path, full_md)

    if readme_path is not None and readme_path.exists():
        update_readme_catalog_block(readme_path, inner_md)

    propagated_repos: list[str] = []
    if args.propagate and repos_root is not None and repos_root.exists():
        for repo_dir in sorted(repos_root.iterdir()):
            if not repo_dir.is_dir() or repo_dir.name.startswith("."):
                continue
            repo_catalog_path = repo_dir / "catalog" / "live_snapshot.json"
            repo_prev = load_json_if_exists(repo_catalog_path)
            repo_effective, _ = reconcile_snapshot_with_previous(
                fresh_snapshot,
                repo_prev,
                force=args.force,
            )
            repo_json_text = json.dumps(repo_effective, ensure_ascii=False, indent=2) + "\n"
            repo_inner_md = render_catalog_block_inner(repo_effective)

            assert_policy_clean(repo_json_text, label=str(repo_catalog_path))
            repo_changed = write_text_if_changed(repo_catalog_path, repo_json_text)

            pkg_snap_path = repo_dir / "src" / "x_apikey_mcp" / "live_snapshot.json"
            if pkg_snap_path.exists():
                pkg_changed = write_text_if_changed(pkg_snap_path, repo_json_text)
                repo_changed = repo_changed or pkg_changed

            repo_readme = repo_dir / "README.md"
            if repo_readme.exists():
                readme_changed = update_readme_catalog_block(repo_readme, repo_inner_md)
                repo_changed = repo_changed or readme_changed

            status_tag = "updated" if repo_changed else "unchanged"
            propagated_repos.append(f"{repo_dir.name}({status_tag})")

    summary = effective_snapshot["summary"]
    state_str = "UPDATED" if (wrote_json or primary_changed) else "UNCHANGED"
    print(
        f"[OK] [{state_str}] Synced {summary['total_models']} active models "
        f"(chat={len(summary['chat_models'])}, image={len(summary['image_models'])}, "
        f"embedding={len(summary['embedding_models'])}, decision={len(summary['decision_models'])}), "
        f"storefront_skus={effective_snapshot['storefront']['total_skus']} -> {out_path}"
    )
    if md_path is not None:
        md_state = "UPDATED" if wrote_md else "UNCHANGED"
        print(f"[OK] [{md_state}] Markdown catalog -> {md_path}")
    if propagated_repos:
        print(f"[OK] Propagated repos: {', '.join(propagated_repos)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
