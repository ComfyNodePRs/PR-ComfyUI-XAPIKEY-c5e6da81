"""
ComfyUI Custom Nodes implementation for X-APIKEY (https://x-apikey.com).

Features:
- Dynamic model dropdowns populated live from https://x-apikey.com/api/pricing
  with short TTL caching and instant offline fallback to catalog/live_snapshot.json.
- API key resolution from node widget input `api_key` or `XAPIKEY_API_KEY` env var.
- Full ComfyUI IMAGE tensor compatibility ([B, H, W, 3] float32 in [0..1]) via torch
  when running inside ComfyUI, or numpy float32 [B, H, W, 3] when tested standalone.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

import numpy as np
from PIL import Image

ORIGIN = "https://x-apikey.com"
DEFAULT_API_BASE = "https://api.x-apikey.com/v1"
PRICING_URL = f"{ORIGIN}/api/pricing"
STATUS_URL = f"{ORIGIN}/api/status"
XVOICE_CAPS_URL = f"{ORIGIN}/api/xvoice/capabilities"
XVOICE_TTS_URL = f"{ORIGIN}/api/xvoice/tts"

USER_AGENT = "ComfyUI-XAPIKEY/0.1.0 (+https://x-apikey.com)"
SNAPSHOT_PATH = Path(__file__).resolve().parent / "catalog" / "live_snapshot.json"
SETTINGS_PATH = Path(__file__).resolve().parent / "settings.json"

OFFICIAL_API_HOSTS: frozenset[str] = frozenset({"api.x-apikey.com", "x-apikey.com"})
OFFICIAL_IMAGE_HOST_SUFFIXES: tuple[str, ...] = ("x-apikey.com",)
MAX_IMAGE_DOWNLOAD_BYTES = 50 * 1024 * 1024
MAX_REDIRECTS = 5

DEFAULT_CHAT_MODEL = "deepseek-v4.1-flash-1017"
DEFAULT_IMAGE_MODEL = "gpt-2.6-flare-4k"

FALLBACK_CHAT_MODELS: list[str] = [
    "deepseek-v4.1-flash-1017",
    "glm-5.3-flash",
    "gpt-6-astra",
    "gpt-6-luna",
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "gpt-6.2-astra",
    "gpt-6.2-sol",
    "hy4-flash",
    "minimax-m3.1-flash",
    "qwen3.8-flash",
]

FALLBACK_IMAGE_MODELS: list[str] = [
    "gpt-2.6-flare",
    "gpt-2.6-flare-4k",
    "gpt-2.6-sunburst",
    "gpt-2.6-sunburst-4k",
]

_CATALOG_CACHE: dict[str, Any] | None = None
_CATALOG_CACHE_TS: float = 0.0
_CATALOG_TTL_SECONDS: float = 300.0


def classify_model_category(raw_model: dict[str, Any]) -> str:
    """Classify a raw model record from /api/pricing into chat, image, embedding, or decision."""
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


def _normalize_host_list(raw: Any) -> frozenset[str]:
    """Normalize a list of configured hostnames from settings.json into lowercase hostnames."""
    if not isinstance(raw, list):
        return frozenset()
    hosts: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        candidate = item.strip().lower().rstrip(".")
        if not candidate:
            continue
        if "://" in candidate:
            parsed = urllib.parse.urlparse(candidate)
            candidate = (parsed.hostname or "").strip().lower().rstrip(".")
        else:
            # Strip optional :port while keeping raw host check strict.
            candidate = candidate.split("/", 1)[0].split(":", 1)[0].strip().rstrip(".")
        if candidate:
            hosts.add(candidate)
    return frozenset(hosts)


def _load_operator_settings() -> tuple[frozenset[str], frozenset[str]]:
    """Read operator-managed host allowlists from settings.json on disk (never from workflow inputs)."""
    if not SETTINGS_PATH.exists():
        return frozenset(), frozenset()
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return frozenset(), frozenset()
    if not isinstance(data, dict):
        return frozenset(), frozenset()
    return (
        _normalize_host_list(data.get("allowed_api_hosts")),
        _normalize_host_list(data.get("allowed_image_hosts")),
    )


def _is_public_ip(ip_str: str) -> bool:
    """Return True only when ip_str is a globally routable IP address."""
    try:
        ip = ipaddress.ip_address(ip_str.split("%", 1)[0])
    except ValueError:
        return False
    return bool(ip.is_global)


def _host_allowed(
    host: str,
    exact_hosts: frozenset[str],
    allowed_suffixes: tuple[str, ...] = (),
) -> bool:
    """Check whether normalized hostname matches an exact allowlisted host or suffix."""
    normalized = host.strip().lower().rstrip(".")
    if not normalized:
        return False
    if normalized in exact_hosts:
        return True
    for suffix in allowed_suffixes:
        s = suffix.strip().lower().lstrip(".")
        if normalized == s or normalized.endswith(f".{s}"):
            return True
    return False


def _assert_host_resolves_public(host: str, port: int = 443) -> None:
    """Reject raw IP literals and ensure every DNS resolution target is a globally routable IP."""
    normalized = host.strip().lower().rstrip(".")
    if not normalized:
        raise ValueError("URL hostname is empty.")
    try:
        ipaddress.ip_address(normalized)
    except ValueError:
        pass
    else:
        raise ValueError(f"Direct IP literal hosts are not allowed: {normalized}")

    try:
        infos = socket.getaddrinfo(normalized, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise RuntimeError(f"Failed to resolve host '{normalized}': {exc}") from None

    resolved_ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if isinstance(sockaddr, tuple) and sockaddr:
            resolved_ips.append(str(sockaddr[0]))

    if not resolved_ips:
        raise ValueError(f"Host '{normalized}' did not resolve to any IP addresses.")
    for ip_str in resolved_ips:
        if not _is_public_ip(ip_str):
            raise ValueError(f"Blocked non-public IP resolution for host '{normalized}': {ip_str}")


def _parse_https_url(url: str, *, allow_query_or_fragment: bool) -> urllib.parse.ParseResult:
    """Parse URL and enforce HTTPS with no embedded credentials."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("URL must not be empty.")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Only HTTPS URLs are permitted (got scheme '{parsed.scheme or 'none'}').")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs containing embedded credentials are not permitted.")
    if not parsed.hostname:
        raise ValueError("URL is missing a hostname.")
    if not allow_query_or_fragment and (parsed.query or parsed.fragment or parsed.params):
        raise ValueError("api_base must not contain query parameters, params, or fragments.")
    return parsed


def validate_api_base(api_base: str | None) -> tuple[str, bool]:
    """
    Validate api_base against official X-APIKEY hosts or operator-configured settings.json hosts.
    Returns (normalized_base_url, is_official_host).
    """
    candidate = (api_base or DEFAULT_API_BASE).strip() or DEFAULT_API_BASE
    parsed = _parse_https_url(candidate, allow_query_or_fragment=False)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    is_official = host in OFFICIAL_API_HOSTS
    operator_api_hosts, _ = _load_operator_settings()
    if not is_official and not _host_allowed(host, operator_api_hosts):
        raise ValueError(
            f"Untrusted api_base host '{host}'. Requests are restricted to official X-APIKEY hosts "
            f"({', '.join(sorted(OFFICIAL_API_HOSTS))}) or hosts configured in {SETTINGS_PATH.name}."
        )
    _assert_host_resolves_public(host, parsed.port or 443)
    clean_path = (parsed.path or "").rstrip("/")
    clean_url = urllib.parse.urlunparse(("https", parsed.netloc, clean_path, "", "", ""))
    return clean_url, is_official


def validate_image_url(url: str, *, extra_allowed_hosts: frozenset[str] = frozenset()) -> str:
    """Validate an image download URL over HTTPS against allowlisted public hosts."""
    parsed = _parse_https_url(url, allow_query_or_fragment=True)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    operator_api_hosts, operator_image_hosts = _load_operator_settings()
    allowed_exact = OFFICIAL_API_HOSTS | operator_api_hosts | operator_image_hosts | extra_allowed_hosts
    if not _host_allowed(host, allowed_exact, OFFICIAL_IMAGE_HOST_SUFFIXES):
        raise ValueError(
            f"Blocked image download from untrusted host '{host}'. Only HTTPS downloads from "
            f"X-APIKEY hosts or allowlisted hosts in {SETTINGS_PATH.name} are permitted."
        )
    _assert_host_resolves_public(host, parsed.port or 443)
    return (url or "").strip()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP redirects on authenticated API requests so keys are never forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise RuntimeError(f"Refusing HTTP {code} redirect on authenticated API request.")


class _SafeImageRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect hop for HTTPS + host allowlist + public IP and strip credentials."""

    def __init__(self, extra_allowed_hosts: frozenset[str] = frozenset()) -> None:
        self.extra_allowed_hosts = extra_allowed_hosts
        self.redirect_count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        self.redirect_count += 1
        if self.redirect_count > MAX_REDIRECTS:
            raise RuntimeError(f"Exceeded maximum redirect limit ({MAX_REDIRECTS}) while downloading image.")
        target = urllib.parse.urljoin(req.full_url, str(newurl))
        validate_image_url(target, extra_allowed_hosts=self.extra_allowed_hosts)
        next_req = super().redirect_request(req, fp, code, msg, headers, target)
        if next_req is not None:
            for hdr_name in ("Authorization", "authorization", "X-Api-Key", "x-api-key"):
                next_req.remove_header(hdr_name)
        return next_req


def _build_https_opener(redirect_handler: urllib.request.BaseHandler) -> urllib.request.OpenerDirector:
    """Construct an OpenerDirector restricted strictly to HTTPS (no http://, file://, ftp://)."""
    ctx = ssl.create_default_context()
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPSHandler(context=ctx))
    opener.add_handler(redirect_handler)
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    return opener


def _http_get_json(url: str, timeout: float = 4.0) -> Any:
    """Fetch JSON over HTTPS using an HTTPS-only opener with Cloudflare-friendly UA."""
    parsed = _parse_https_url(url, allow_query_or_fragment=True)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    operator_api_hosts, _ = _load_operator_settings()
    if not _host_allowed(host, OFFICIAL_API_HOSTS | operator_api_hosts):
        raise ValueError(f"Refusing JSON GET to untrusted host '{host}'.")
    _assert_host_resolves_public(host, parsed.port or 443)
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = _build_https_opener(_NoRedirectHandler())
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float = 90.0,
) -> dict[str, Any]:
    """Send JSON POST over HTTPS to a validated host with redirects disabled."""
    parsed = _parse_https_url(url, allow_query_or_fragment=False)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    operator_api_hosts, _ = _load_operator_settings()
    if not _host_allowed(host, OFFICIAL_API_HOSTS | operator_api_hosts):
        raise ValueError(f"Refusing authenticated POST to untrusted host '{host}'.")
    _assert_host_resolves_public(host, parsed.port or 443)

    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    req_headers.update(headers)
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body_bytes, headers=req_headers, method="POST")
    opener = _build_https_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw_text = resp.read().decode("utf-8")
            return json.loads(raw_text)
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            err_body = ""
        # Redact any sk- pattern if upstream ever echoed a token
        err_body = re.sub(r"sk-[A-Za-z0-9_\-]{8,}", "[REDACTED_KEY]", err_body)
        raise RuntimeError(f"X-APIKEY HTTP {exc.code} from {url}: {err_body or exc.reason}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"X-APIKEY network error calling {url}: {exc.reason}") from None


def _http_get_bytes(
    url: str,
    timeout: float = 60.0,
    *,
    extra_allowed_hosts: frozenset[str] = frozenset(),
) -> bytes:
    """Download binary content over HTTPS from allowlisted hosts (including redirect hops)."""
    safe_url = validate_image_url(url, extra_allowed_hosts=extra_allowed_hosts)
    req = urllib.request.Request(safe_url, headers={"User-Agent": USER_AGENT}, method="GET")
    opener = _build_https_opener(_SafeImageRedirectHandler(extra_allowed_hosts=extra_allowed_hosts))
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl() if hasattr(resp, "geturl") else safe_url
            validate_image_url(final_url, extra_allowed_hosts=extra_allowed_hosts)
            raw = resp.read(MAX_IMAGE_DOWNLOAD_BYTES + 1)
            if len(raw) > MAX_IMAGE_DOWNLOAD_BYTES:
                raise RuntimeError(f"Image response exceeded {MAX_IMAGE_DOWNLOAD_BYTES} bytes limit.")
            return raw
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"X-APIKEY HTTP {exc.code} downloading image from {safe_url}: {exc.reason}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"X-APIKEY network error downloading image: {exc.reason}") from None


def _load_local_snapshot() -> dict[str, Any] | None:
    """Load catalog/live_snapshot.json from disk if available."""
    if not SNAPSHOT_PATH.exists():
        return None
    try:
        data = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("models"), list):
            return data
    except Exception:
        return None
    return None


def _normalize_pricing_payload(
    pricing_payload: dict[str, Any],
    status_payload: dict[str, Any] | None = None,
    xvoice_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize live /api/pricing (+ optional /api/status & /api/xvoice/capabilities) into catalog dict."""
    status_data = (status_payload or {}).get("data") if isinstance(status_payload, dict) else {}
    if not isinstance(status_data, dict):
        status_data = {}

    usd_rate = float(status_data.get("usd_exchange_rate") or status_data.get("price") or 26000.0)
    if usd_rate <= 0:
        usd_rate = 26000.0
    usd_rate_clean: int | float = int(usd_rate) if usd_rate.is_integer() else usd_rate

    usdt_raw = float(status_data.get("usdt_vnd_rate") or status_data.get("usdt_exchange_rate") or 25000.0)
    usdt_clean: int | float = int(usdt_raw) if usdt_raw.is_integer() else usdt_raw

    vendors_map: dict[int, str] = {}
    for v in pricing_payload.get("vendors") or []:
        if isinstance(v, dict) and "id" in v and "name" in v:
            vendors_map[int(v["id"])] = str(v["name"])

    models: list[dict[str, Any]] = []
    for rm in sorted(pricing_payload.get("data") or [], key=lambda x: str(x.get("model_name") or "")):
        model_id = str(rm.get("model_name") or "").strip()
        if not model_id:
            continue
        category = classify_model_category(rm)
        vendor_id = rm.get("vendor_id")
        vendor_name = vendors_map.get(int(vendor_id), "Unknown") if vendor_id is not None else "Unknown"
        quota_type = int(rm.get("quota_type") or 0)
        is_4k = "4k" in model_id.lower()
        ctx_len = rm.get("context_length")

        entry: dict[str, Any] = {
            "id": model_id,
            "category": category,
            "vendor": vendor_name,
            "quota_type": quota_type,
            "is_4k": is_4k,
            "context_length": int(ctx_len) if isinstance(ctx_len, (int, float)) else None,
        }
        if quota_type == 1:
            per_req_raw = rm.get("image_vnd_per_call")
            if per_req_raw is None:
                per_req_raw = rm.get("model_price") or 0
            per_req_vnd = float(per_req_raw)
            entry["per_request_vnd"] = int(per_req_vnd) if per_req_vnd.is_integer() else per_req_vnd
            entry["per_request_usd"] = round(per_req_vnd / usd_rate, 4)
        else:
            in_vnd = float(rm.get("input_vnd_per_million") or 0)
            out_vnd = float(rm.get("output_vnd_per_million") or 0)
            cache_vnd = float(rm.get("cache_read_vnd_per_million") or 0)
            entry["input_vnd_per_million"] = int(in_vnd) if in_vnd.is_integer() else in_vnd
            entry["output_vnd_per_million"] = int(out_vnd) if out_vnd.is_integer() else out_vnd
            entry["cache_read_vnd_per_million"] = int(cache_vnd) if cache_vnd.is_integer() else cache_vnd
            entry["input_usd_per_million"] = round(in_vnd / usd_rate, 4)
            entry["output_usd_per_million"] = round(out_vnd / usd_rate, 4)
            entry["cache_read_usd_per_million"] = round(cache_vnd / usd_rate, 4)

        models.append(entry)

    chat_models = [m["id"] for m in models if m["category"] == "chat"]
    image_models = [m["id"] for m in models if m["category"] == "image"]
    embedding_models = [m["id"] for m in models if m["category"] == "embedding"]
    decision_models = [m["id"] for m in models if m["category"] == "decision"]

    xvoice_info: dict[str, Any] = {
        "tier": "studio",
        "vnd_per_credit": 6.32,
        "tts_endpoint": XVOICE_TTS_URL,
        "enabled_features": ["tts", "stt"],
    }
    if isinstance(xvoice_payload, dict):
        feats = xvoice_payload.get("features")
        enabled = sorted(str(k) for k, v in (feats or {}).items() if v is True)
        xvoice_info = {
            "tier": str(xvoice_payload.get("tier") or "studio"),
            "vnd_per_credit": xvoice_payload.get("vnd_per_credit"),
            "tts_endpoint": XVOICE_TTS_URL,
            "enabled_features": enabled or ["tts"],
        }

    return {
        "source": "live",
        "synced_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "origin": ORIGIN,
        "api_base": DEFAULT_API_BASE,
        "rates": {
            "credit_vnd": 1000,
            "usd_exchange_rate": usd_rate_clean,
            "usdt_vnd_rate": usdt_clean,
        },
        "pricing_policy": {
            "model": "Self-serve Pay-As-You-Go",
            "minimum_topup": "~$1 USD",
            "credit_value": "1 credit = 1,000 VND",
            "monthly_lock_in": False,
            "auto_refund_on_upstream_failure": True,
        },
        "models": models,
        "summary": {
            "total_models": len(models),
            "chat_models": chat_models,
            "image_models": image_models,
            "embedding_models": embedding_models,
            "decision_models": decision_models,
        },
        "xvoice": xvoice_info,
    }


def get_live_or_cached_catalog(force_refresh: bool = False, include_full_status: bool = False) -> dict[str, Any]:
    """
    Fetch active models from https://x-apikey.com/api/pricing with short TTL cache,
    falling back immediately to catalog/live_snapshot.json so ComfyUI boots smoothly offline.
    """
    global _CATALOG_CACHE, _CATALOG_CACHE_TS

    now = time.monotonic()
    if (
        not force_refresh
        and not include_full_status
        and _CATALOG_CACHE is not None
        and (now - _CATALOG_CACHE_TS) < _CATALOG_TTL_SECONDS
    ):
        return _CATALOG_CACHE

    offline_mode = os.environ.get("XAPIKEY_OFFLINE", "").strip().lower() in {"1", "true", "yes"}
    if not offline_mode:
        try:
            pricing_payload = _http_get_json(PRICING_URL, timeout=3.5)
            status_payload = None
            xvoice_payload = None
            if include_full_status:
                try:
                    status_payload = _http_get_json(STATUS_URL, timeout=4.0)
                except Exception:
                    status_payload = None
                try:
                    xvoice_payload = _http_get_json(XVOICE_CAPS_URL, timeout=4.0)
                except Exception:
                    xvoice_payload = None
            if isinstance(pricing_payload, dict) and pricing_payload.get("data"):
                catalog = _normalize_pricing_payload(
                    pricing_payload,
                    status_payload=status_payload,
                    xvoice_payload=xvoice_payload,
                )
                if not include_full_status and catalog["rates"]["usd_exchange_rate"] == 26000:
                    local_snap = _load_local_snapshot()
                    if local_snap and isinstance(local_snap.get("rates"), dict):
                        catalog["rates"] = local_snap["rates"]
                    if local_snap and isinstance(local_snap.get("xvoice"), dict):
                        catalog["xvoice"] = local_snap["xvoice"]
                _CATALOG_CACHE = catalog
                _CATALOG_CACHE_TS = now
                return catalog
        except Exception:
            pass

    snapshot = _load_local_snapshot()
    if snapshot is not None:
        snap_copy = dict(snapshot)
        snap_copy["source"] = "local_snapshot"
        _CATALOG_CACHE = snap_copy
        _CATALOG_CACHE_TS = now
        return snap_copy

    fallback = {
        "source": "builtin_fallback",
        "synced_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "origin": ORIGIN,
        "api_base": DEFAULT_API_BASE,
        "rates": {"credit_vnd": 1000, "usd_exchange_rate": 26000, "usdt_vnd_rate": 25000},
        "pricing_policy": {
            "model": "Self-serve Pay-As-You-Go",
            "minimum_topup": "~$1 USD",
            "credit_value": "1 credit = 1,000 VND",
            "monthly_lock_in": False,
            "auto_refund_on_upstream_failure": True,
        },
        "models": [],
        "summary": {
            "total_models": len(FALLBACK_CHAT_MODELS) + len(FALLBACK_IMAGE_MODELS),
            "chat_models": list(FALLBACK_CHAT_MODELS),
            "image_models": list(FALLBACK_IMAGE_MODELS),
            "embedding_models": [],
            "decision_models": [],
        },
        "xvoice": {
            "tier": "studio",
            "vnd_per_credit": 6.32,
            "tts_endpoint": XVOICE_TTS_URL,
            "enabled_features": ["tts", "stt"],
        },
    }
    _CATALOG_CACHE = fallback
    _CATALOG_CACHE_TS = now
    return fallback


def get_active_chat_models() -> tuple[list[str], str]:
    """Return active chat model list and default chat model for ComfyUI dropdowns."""
    catalog = get_live_or_cached_catalog()
    models = list((catalog.get("summary") or {}).get("chat_models") or [])
    if not models:
        models = list(FALLBACK_CHAT_MODELS)
    default_model = DEFAULT_CHAT_MODEL if DEFAULT_CHAT_MODEL in models else models[0]
    return models, default_model


def get_active_image_models() -> tuple[list[str], str]:
    """Return active image model list and default 4K image model for ComfyUI dropdowns."""
    catalog = get_live_or_cached_catalog()
    models = list((catalog.get("summary") or {}).get("image_models") or [])
    if not models:
        models = list(FALLBACK_IMAGE_MODELS)
    default_model = DEFAULT_IMAGE_MODEL if DEFAULT_IMAGE_MODEL in models else models[0]
    return models, default_model


def resolve_api_key(node_api_key: str | None = None, *, allow_env: bool = True) -> str:
    """Resolve X-APIKEY API key from widget input or XAPIKEY_API_KEY (official hosts only)."""
    candidate = (node_api_key or "").strip()
    if candidate:
        return candidate
    env_key = os.environ.get("XAPIKEY_API_KEY", "").strip()
    if env_key:
        if not allow_env:
            raise ValueError(
                "Refusing to send XAPIKEY_API_KEY environment variable to a non-official host. "
                "Provide an explicit 'api_key' widget value or use https://api.x-apikey.com/v1."
            )
        return env_key
    raise ValueError(
        "X-APIKEY API key is required. Paste your key into the 'api_key' node input "
        "or set the XAPIKEY_API_KEY environment variable. Get a self-serve Pay-As-You-Go "
        "key starting from ~$1 USD (1 credit = 1,000 VND) at https://x-apikey.com"
    )


def resolve_output_directory(custom_dir: str | None = None) -> Path:
    """Resolve ComfyUI output directory or local fallback output folder."""
    if custom_dir and custom_dir.strip():
        out = Path(custom_dir.strip()).expanduser().resolve()
        out.mkdir(parents=True, exist_ok=True)
        return out

    try:
        import folder_paths  # type: ignore[import-not-found]

        comfy_out = Path(folder_paths.get_output_directory()).resolve()
        comfy_out.mkdir(parents=True, exist_ok=True)
        return comfy_out
    except Exception:
        local_out = (Path(__file__).resolve().parent / "output").resolve()
        local_out.mkdir(parents=True, exist_ok=True)
        return local_out


def decode_images_to_comfy_batch(raw_images: list[bytes]) -> Any:
    """
    Convert raw image byte buffers into ComfyUI IMAGE format [B, H, W, 3] float32 in [0..1].
    Returns a torch.Tensor when PyTorch is available in ComfyUI, or a numpy.ndarray standalone.
    """
    if not raw_images:
        raise ValueError("No image data returned by X-APIKEY image generation endpoint.")

    arrays: list[np.ndarray] = []
    target_size: tuple[int, int] | None = None

    for raw in raw_images:
        with Image.open(io.BytesIO(raw)) as pil_img:
            rgb = pil_img.convert("RGB")
            if target_size is None:
                target_size = rgb.size
            elif rgb.size != target_size:
                rgb = rgb.resize(target_size, Image.Resampling.LANCZOS)
            arr = np.asarray(rgb, dtype=np.float32) / 255.0
            arrays.append(arr)

    batch = np.stack(arrays, axis=0).astype(np.float32)
    try:
        import torch  # type: ignore[import-not-found]

        return torch.from_numpy(batch)
    except ImportError:
        return batch


class XApiKeyChatLLM:
    """
    OpenAI-compatible LLM Prompt Generator & Enhancer powered by X-APIKEY.
    Outputs a STRING ready to wire straight into CLIPTextEncode or downstream 4K Image / TTS nodes.
    """

    @classmethod
    def INPUT_TYPES(cls) -> dict[str, Any]:
        chat_models, default_model = get_active_chat_models()
        return {
            "required": {
                "prompt": (
                    "STRING",
                    {
                        "multiline": True,
                        "default": "Cinematic 4K night market in Saigon after rain, neon reflections, 35mm film look",
                    },
                ),
                "model": (chat_models, {"default": default_model}),
                "system_prompt": (
                    "STRING",
                    {
                        "multiline": True,
                        "default": (
                            "You are an expert visual prompt engineer for ComfyUI. "
                            "Return only the final vivid prompt text without markdown fences."
                        ),
                    },
                ),
                "temperature": (
                    "FLOAT",
                    {"default": 0.7, "min": 0.0, "max": 2.0, "step": 0.05},
                ),
                "max_tokens": (
                    "INT",
                    {"default": 512, "min": 1, "max": 16384, "step": 1},
                ),
            },
            "optional": {
                "api_key": ("STRING", {"multiline": False, "default": ""}),
                "api_base": ("STRING", {"multiline": False, "default": DEFAULT_API_BASE}),
                "seed": ("INT", {"default": 0, "min": 0, "max": 2147483647}),
            },
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("prompt_text",)
    FUNCTION = "generate_prompt"
    CATEGORY = "X-APIKEY"

    def generate_prompt(
        self,
        prompt: str,
        model: str,
        system_prompt: str = "",
        temperature: float = 0.7,
        max_tokens: int = 512,
        api_key: str = "",
        api_base: str = DEFAULT_API_BASE,
        seed: int = 0,
    ) -> tuple[str]:
        base_url, is_official = validate_api_base(api_base)
        key = resolve_api_key(api_key, allow_env=is_official)
        endpoint = f"{base_url}/chat/completions"

        messages: list[dict[str, str]] = []
        if system_prompt and system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt.strip()})
        messages.append({"role": "user", "content": prompt})

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": float(temperature),
            "max_tokens": int(max_tokens),
        }
        if seed and int(seed) > 0:
            payload["seed"] = int(seed)

        resp = _http_post_json(
            endpoint,
            payload=payload,
            headers={"Authorization": f"Bearer {key}"},
            timeout=90.0,
        )

        choices = resp.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise RuntimeError(f"Unexpected chat response structure from X-APIKEY: {list(resp.keys())}")

        msg = choices[0].get("message") or {}
        content = msg.get("content", "")
        if isinstance(content, list):
            parts = [
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict) and part.get("text")
            ]
            text_out = "\n".join(parts).strip()
        else:
            text_out = str(content or "").strip()

        return (text_out,)


class XApiKeyImage4K:
    """
    4K & Standard Image Generator via X-APIKEY (/v1/images/generations).
    Decodes returned b64_json or URL into ComfyUI IMAGE tensor [B, H, W, 3] float32 [0..1].
    """

    @classmethod
    def INPUT_TYPES(cls) -> dict[str, Any]:
        image_models, default_model = get_active_image_models()
        return {
            "required": {
                "prompt": (
                    "STRING",
                    {
                        "multiline": True,
                        "default": "Ultra-detailed 4K architectural photography of a sunlit glass botanical atrium",
                    },
                ),
                "model": (image_models, {"default": default_model}),
                "size": (
                    [
                        "1024x1024",
                        "1536x1024",
                        "1024x1536",
                        "2048x2048",
                        "3840x2160",
                        "2160x3840",
                        "4096x4096",
                    ],
                    {"default": "1024x1024"},
                ),
                "n": ("INT", {"default": 1, "min": 1, "max": 4, "step": 1}),
            },
            "optional": {
                "api_key": ("STRING", {"multiline": False, "default": ""}),
                "api_base": ("STRING", {"multiline": False, "default": DEFAULT_API_BASE}),
                "seed": ("INT", {"default": 0, "min": 0, "max": 2147483647}),
            },
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("image",)
    FUNCTION = "generate_image"
    CATEGORY = "X-APIKEY"

    def generate_image(
        self,
        prompt: str,
        model: str,
        size: str = "1024x1024",
        n: int = 1,
        api_key: str = "",
        api_base: str = DEFAULT_API_BASE,
        seed: int = 0,
    ) -> tuple[Any]:
        base_url, is_official = validate_api_base(api_base)
        key = resolve_api_key(api_key, allow_env=is_official)
        endpoint = f"{base_url}/images/generations"

        payload: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "size": size,
            "n": int(n),
        }
        if seed and int(seed) > 0:
            payload["seed"] = int(seed)

        resp = _http_post_json(
            endpoint,
            payload=payload,
            headers={"Authorization": f"Bearer {key}"},
            timeout=180.0,
        )

        items = resp.get("data") or []
        if not items or not isinstance(items, list):
            raise RuntimeError(f"Unexpected image generation response from X-APIKEY: {list(resp.keys())}")

        api_host = (urllib.parse.urlparse(base_url).hostname or "").strip().lower().rstrip(".")
        extra_hosts = frozenset({api_host}) if api_host else frozenset()

        raw_buffers: list[bytes] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            b64_val = item.get("b64_json") or item.get("b64")
            if isinstance(b64_val, str) and b64_val.strip():
                clean_b64 = b64_val.strip()
                if clean_b64.startswith("data:"):
                    clean_b64 = clean_b64.split(",", 1)[1]
                raw_buffers.append(base64.b64decode(clean_b64))
            elif isinstance(item.get("url"), str) and item["url"].strip():
                raw_buffers.append(
                    _http_get_bytes(
                        item["url"].strip(),
                        timeout=90.0,
                        extra_allowed_hosts=extra_hosts,
                    )
                )

        image_batch = decode_images_to_comfy_batch(raw_buffers)
        return (image_batch,)


class XApiKeyXVoiceTTS:
    """
    XVoice Studio Text-to-Speech via https://x-apikey.com/api/xvoice/tts.
    Saves synthesized MP3 audio into ComfyUI's output directory for talking-head & lipsync video graphs.
    """

    @classmethod
    def INPUT_TYPES(cls) -> dict[str, Any]:
        return {
            "required": {
                "text": (
                    "STRING",
                    {
                        "multiline": True,
                        "default": "Welcome to X-APIKEY unified multimodal nodes for ComfyUI.",
                    },
                ),
                "voice": ("STRING", {"multiline": False, "default": "adam"}),
                "filename_prefix": ("STRING", {"multiline": False, "default": "xvoice_tts"}),
            },
            "optional": {
                "api_key": ("STRING", {"multiline": False, "default": ""}),
                "output_dir": ("STRING", {"multiline": False, "default": ""}),
            },
        }

    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("audio_path", "duration_or_bytes_info")
    FUNCTION = "synthesize_speech"
    OUTPUT_NODE = True
    CATEGORY = "X-APIKEY"

    def synthesize_speech(
        self,
        text: str,
        voice: str = "adam",
        filename_prefix: str = "xvoice_tts",
        api_key: str = "",
        output_dir: str = "",
    ) -> tuple[str, str]:
        clean_text = (text or "").strip()
        if not clean_text:
            raise ValueError("XApiKeyXVoiceTTS requires non-empty input 'text'.")

        key = resolve_api_key(api_key)
        voice_id = (voice or "adam").strip() or "adam"

        headers = {
            "Authorization": f"Bearer {key}",
            "Origin": ORIGIN,
            "Referer": f"{ORIGIN}/xvoice",
        }
        payload = {
            "text": clean_text,
            "voice": voice_id,
        }

        resp = _http_post_json(
            XVOICE_TTS_URL,
            payload=payload,
            headers=headers,
            timeout=95.0,
        )

        if resp.get("success") is False:
            raise RuntimeError(f"XVoice Studio TTS error: {resp.get('message') or 'request failed'}")

        data_obj = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        b64_audio = str((data_obj or {}).get("audio_base64") or "")
        if not b64_audio:
            raise RuntimeError("XVoice Studio TTS did not return audio_base64 payload.")
        if b64_audio.startswith("data:"):
            b64_audio = b64_audio.split(",", 1)[1]

        audio_bytes = base64.b64decode(b64_audio)
        if len(audio_bytes) < 256:
            raise RuntimeError(f"XVoice Studio TTS returned unexpectedly small audio ({len(audio_bytes)} bytes).")

        out_folder = resolve_output_directory(output_dir)
        safe_prefix = re.sub(r"[^A-Za-z0-9_\-]+", "_", filename_prefix.strip() or "xvoice_tts").strip("_") or "xvoice_tts"
        digest = hashlib.sha256(f"{voice_id}\x00{clean_text}".encode("utf-8")).hexdigest()[:10]
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        out_path = out_folder / f"{safe_prefix}_{ts}_{digest}.mp3"
        out_path.write_bytes(audio_bytes)

        # Estimate MP3 duration assuming ~128 kbps CBR fallback if duration metadata is absent
        est_duration = (
            float(data_obj.get("duration"))
            if isinstance((data_obj or {}).get("duration"), (int, float))
            else round((len(audio_bytes) * 8) / 128000.0, 2)
        )
        info_payload = {
            "file": out_path.name,
            "voice": voice_id,
            "bytes": len(audio_bytes),
            "kilobytes": round(len(audio_bytes) / 1024.0, 2),
            "estimated_duration_sec": est_duration,
            "characters": len(clean_text),
        }
        return (str(out_path), json.dumps(info_payload, ensure_ascii=False))


class XApiKeyLiveCatalogInfo:
    """
    Live Models, Rates & XVoice Capabilities Inspector for ComfyUI.
    Queries /api/pricing, /api/status, and /api/xvoice/capabilities (no API key needed)
    and outputs formatted summary text + structured JSON.
    """

    @classmethod
    def INPUT_TYPES(cls) -> dict[str, Any]:
        return {
            "required": {
                "refresh_live": ("BOOLEAN", {"default": True}),
                "category_filter": (
                    ["all", "chat", "image", "embedding", "decision"],
                    {"default": "all"},
                ),
            }
        }

    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("summary_text", "catalog_json")
    FUNCTION = "inspect_catalog"
    CATEGORY = "X-APIKEY"

    def inspect_catalog(
        self,
        refresh_live: bool = True,
        category_filter: str = "all",
    ) -> tuple[str, str]:
        catalog = get_live_or_cached_catalog(
            force_refresh=bool(refresh_live),
            include_full_status=bool(refresh_live),
        )
        rates = catalog.get("rates") or {}
        xvoice = catalog.get("xvoice") or {}
        all_models = list(catalog.get("models") or [])

        if category_filter != "all":
            filtered_models = [m for m in all_models if m.get("category") == category_filter]
        else:
            filtered_models = all_models

        credit_vnd = rates.get("credit_vnd", 1000)
        usd_rate = rates.get("usd_exchange_rate", 26000)

        lines: list[str] = [
            f"X-APIKEY Live Catalog ({catalog.get('source', 'live')}) @ {catalog.get('synced_at', '')}",
            "Billing: Self-serve Pay-As-You-Go starting from ~$1 USD (no monthly lock-in, 100% auto-refund on upstream failure)",
            f"Rates: 1 credit = {credit_vnd:,} VND | 1 USD ≈ {usd_rate:,} VND",
            f"Gateway: {catalog.get('api_base', DEFAULT_API_BASE)}",
            f"XVoice Studio ({xvoice.get('tier', 'studio')}): {xvoice.get('vnd_per_credit', 6.32)} VND/credit | features={', '.join(xvoice.get('enabled_features') or [])}",
            f"Active Models ({category_filter}): {len(filtered_models)}",
            "-" * 64,
        ]

        for m in filtered_models:
            mid = m.get("id", "")
            cat = m.get("category", "")
            if m.get("quota_type") == 1:
                tag_4k = " [4K]" if m.get("is_4k") else ""
                lines.append(
                    f"• {mid} ({cat}{tag_4k}): ${m.get('per_request_usd', 0):.4f}/req "
                    f"({m.get('per_request_vnd', 0):,} VND/req)"
                )
            else:
                lines.append(
                    f"• {mid} ({cat}): in=${m.get('input_usd_per_million', 0):.4f}/1M "
                    f"({m.get('input_vnd_per_million', 0):,} VND), "
                    f"out=${m.get('output_usd_per_million', 0):.4f}/1M "
                    f"({m.get('output_vnd_per_million', 0):,} VND)"
                )

        payload_out = {
            "synced_at": catalog.get("synced_at"),
            "source": catalog.get("source"),
            "origin": catalog.get("origin", ORIGIN),
            "api_base": catalog.get("api_base", DEFAULT_API_BASE),
            "rates": rates,
            "pricing_policy": catalog.get("pricing_policy"),
            "xvoice": xvoice,
            "category_filter": category_filter,
            "models": filtered_models,
        }
        return ("\n".join(lines), json.dumps(payload_out, ensure_ascii=False, indent=2))


NODE_CLASS_MAPPINGS: dict[str, type] = {
    "XApiKeyChatLLM": XApiKeyChatLLM,
    "XApiKeyImage4K": XApiKeyImage4K,
    "XApiKeyXVoiceTTS": XApiKeyXVoiceTTS,
    "XApiKeyLiveCatalogInfo": XApiKeyLiveCatalogInfo,
}

NODE_DISPLAY_NAME_MAPPINGS: dict[str, str] = {
    "XApiKeyChatLLM": "X-APIKEY LLM Prompt & Enhancer",
    "XApiKeyImage4K": "X-APIKEY 4K Image Generator",
    "XApiKeyXVoiceTTS": "X-APIKEY XVoice Studio TTS",
    "XApiKeyLiveCatalogInfo": "X-APIKEY Live Models & Rates Inspector",
}
