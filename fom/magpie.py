"""Read the Agent plugin preference and the loopback gateway model catalog."""

import json
import re
import urllib.request
from pathlib import Path

from fom.runtime.guard import is_local_model

DEFAULT = "http://127.0.0.1:3425/v1"


def config():
    p = Path.home() / ".fom" / "magpie.json"
    try:
        v = json.loads(p.read_text(encoding="utf-8-sig"))
        if isinstance(v, dict) and v.get("enabled") is True:
            return v
    except (ValueError, OSError):
        pass
    return {}


def base():
    url = str(config().get("api_base", DEFAULT)).rstrip("/")
    if not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost|\[::1\]):\d{1,5}/v1", url):
        raise ValueError("FoM 仅连接本机 Magpie 网关")
    return url


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _opt_int(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float) and value.is_integer() and value > 0:
        return int(value)
    return None


def _extract_pricing(model_obj):
    raw = model_obj.get("pricing")
    if not isinstance(raw, dict):
        return None
    out = {}
    for key in ("prompt", "completion", "input_cache_read", "input_cache_write"):
        if key in raw:
            out[key] = raw[key]
    return out if out else None


def _extract_reasoning(model_obj):
    raw_reasoning = model_obj.get("reasoning")
    raw_levels = model_obj.get("reasoning_levels") or model_obj.get("reasoning_efforts")
    levels = []
    if isinstance(raw_levels, list):
        levels = [str(x) for x in raw_levels if x is not None and str(x)]
    elif isinstance(raw_reasoning, dict):
        cand = raw_reasoning.get("levels") or raw_reasoning.get("efforts") or []
        if isinstance(cand, list):
            levels = [str(x) for x in cand if x is not None and str(x)]
    if isinstance(raw_reasoning, bool):
        has_reasoning = raw_reasoning or bool(levels)
    elif isinstance(raw_reasoning, dict):
        has_reasoning = bool(raw_reasoning.get("enabled", True)) or bool(levels)
    else:
        has_reasoning = bool(levels)
    return has_reasoning, levels


def _pick_provider(endpoints):
    eps = set(endpoints)
    if "/v1/responses" in eps and "/v1/chat/completions" not in eps:
        return "openai-responses"
    if "/v1/messages" in eps and "/v1/chat/completions" not in eps:
        return "anthropic"
    return "openai-chat"


def discover():
    chosen = config().get("model")
    data = []
    error = None
    try:
        api_base = base()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect
        )
        with opener.open(api_base + "/models", timeout=3) as r:
            for m in json.load(r)["data"]:
                name = m.get("id", "")
                if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./:+-]{0,180}", name):
                    continue
                modes = (m.get("modalities") or {}).get("input")
                raw_eps = m.get("native_endpoints") or []
                endpoints = [str(e) for e in raw_eps if isinstance(e, str)]
                context_window = _opt_int(
                    m.get("context_window")
                    if m.get("context_window") is not None
                    else (
                        m.get("context_length")
                        if m.get("context_length") is not None
                        else m.get("max_context_tokens")
                    )
                )
                max_output_tokens = _opt_int(
                    m.get("max_output_tokens")
                    if m.get("max_output_tokens") is not None
                    else (
                        m.get("max_tokens")
                        if m.get("max_tokens") is not None
                        else m.get("output_token_limit")
                    )
                )
                pricing = _extract_pricing(m)
                reasoning, reasoning_levels = _extract_reasoning(m)
                data.append(
                    dict(
                        id=name,
                        label=m.get("display_name") or m.get("name") or name,
                        image=None if not modes else "image" in modes,
                        provider=_pick_provider(endpoints),
                        context_window=context_window,
                        max_output_tokens=max_output_tokens,
                        pricing=pricing,
                        reasoning=reasoning,
                        reasoning_levels=reasoning_levels,
                        native_endpoints=endpoints,
                        local=is_local_model(name, api_base),
                    )
                )
    except Exception as exc:
        error = str(exc)
    return dict(selected=chosen, models=data, error=error)


def discover_all(root=None, global_dir=None):
    """Merge native ProviderRegistry models, ModelRouter groups, built-in gateway, and external Magpie."""
    from fom.engine.gateway import gateway_status
    from fom.engine.registry import ProviderRegistry, read_spine_config
    from fom.engine.router import ModelRouter

    reg = ProviderRegistry(global_dir)
    router = ModelRouter(reg)
    gw = gateway_status(reg.global_dir)
    native_cat = reg.list_models(include_federated_magpie=False)
    native_models = list(native_cat.get("models") or [])
    native_providers = list(native_cat.get("providers") or [])
    prov_by_id = {
        str(p["id"]): p
        for p in native_providers
        if isinstance(p, dict) and p.get("id")
    }
    native_by_id = {
        str(m["id"]): m
        for m in native_models
        if isinstance(m, dict) and m.get("id")
    }
    groups = router.list_groups()
    groups_by_ref = {
        f"group/{g['id']}": g
        for g in groups
        if isinstance(g, dict) and g.get("id")
    }

    def _resolve_group_member_metas(g_obj, visited=None):
        seen_g = set(visited or ())
        g_ref = f"group/{g_obj.get('id')}"
        if g_ref in seen_g:
            return []
        seen_g.add(g_ref)
        resolved = []
        for raw_ref in g_obj.get("models") or []:
            ref = str(raw_ref or "").split("=", 1)[0].strip()
            if not ref:
                continue
            if ref in native_by_id:
                resolved.append(native_by_id[ref])
            elif ref in groups_by_ref:
                resolved.extend(_resolve_group_member_metas(groups_by_ref[ref], seen_g))
        return resolved

    models = []
    seen_ids = set()
    native_count = 0

    for g in groups:
        gid = str(g.get("id") or "")
        if not gid:
            continue
        full_id = f"group/{gid}"
        if full_id in seen_ids:
            continue
        seen_ids.add(full_id)
        native_count += 1
        routing = str(g.get("routing") or "order")
        members = [str(x) for x in (g.get("models") or []) if str(x)]
        member_metas = _resolve_group_member_metas(g)
        cws = [
            int(mm["context_window"])
            for mm in member_metas
            if isinstance(mm.get("context_window"), int) and mm["context_window"] > 0
        ]
        mots = [
            int(mm["max_output_tokens"])
            for mm in member_metas
            if isinstance(mm.get("max_output_tokens"), int) and mm["max_output_tokens"] > 0
        ]
        any_img = any(mm.get("image") is True for mm in member_metas)
        all_no_img = bool(member_metas) and all(mm.get("image") is False for mm in member_metas)
        g_levels = []
        for mm in member_metas:
            for lv in mm.get("reasoning_levels") or []:
                if lv not in g_levels:
                    g_levels.append(str(lv))
        g_pricing = next((mm["pricing"] for mm in member_metas if mm.get("pricing")), None)
        g_local = bool(member_metas) and all(bool(mm.get("local")) for mm in member_metas)
        models.append(
            {
                "id": full_id,
                "label": f"路由组 · {g.get('name') or gid} ({routing})",
                "is_group": True,
                "native_only": True,
                "routing": routing,
                "stays": g.get("stays", "session"),
                "members": members,
                "provider_id": "group",
                "provider": "openai-chat",
                "context_window": min(cws) if cws else None,
                "max_output_tokens": min(mots) if mots else None,
                "pricing": g_pricing,
                "image": True if any_img else (False if all_no_img else None),
                "reasoning": any(bool(mm.get("reasoning")) for mm in member_metas),
                "reasoning_levels": g_levels,
                "local": g_local,
            }
        )

    for m in native_models:
        mid = str(m.get("id") or "")
        if not mid or mid in seen_ids:
            continue
        seen_ids.add(mid)
        native_count += 1
        models.append({**m, "is_group": False, "native_only": True})

    ext = discover()
    ext_models = list(ext.get("models") or [])
    ext_ids = set()
    for m in ext_models:
        mid = str(m.get("id") or "")
        if not mid:
            continue
        ext_ids.add(mid)
        if mid in seen_ids:
            continue
        seen_ids.add(mid)
        models.append({**m, "is_group": False, "native_only": False})

    raw_explicit = (
        native_cat.get("explicit_selected")
        if "explicit_selected" in native_cat
        else read_spine_config(reg.global_dir).get("selected_model")
    )
    spine_sel = str(raw_explicit or "").strip() or None
    if spine_sel and spine_sel.startswith("native:"):
        spine_sel = spine_sel[len("native:") :].strip() or None
    magpie_sel = str(ext.get("selected") or config().get("model") or "").strip() or None

    cred_mids = {
        str(m["id"])
        for m in native_models
        if m.get("id")
        and prov_by_id.get(str(m.get("provider_id") or ""), {}).get("has_credentials")
    }
    first_group_id = next(
        (
            f"group/{g['id']}"
            for g in groups
            if g.get("id")
            and f"group/{g['id']}" in seen_ids
            and any(
                str(ref).split("=", 1)[0].strip() in cred_mids
                for ref in (g.get("models") or [])
            )
        ),
        None,
    ) or next(
        (
            f"group/{g['id']}"
            for g in groups
            if g.get("id") and f"group/{g['id']}" in seen_ids
        ),
        None,
    )
    first_cred_model_id = next(
        (
            str(m["id"])
            for m in native_models
            if m.get("id") and str(m["id"]) in seen_ids and str(m["id"]) in cred_mids
        ),
        None,
    )

    if spine_sel and (not models or spine_sel in seen_ids):
        selected = spine_sel
    elif magpie_sel and magpie_sel in ext_ids:
        selected = magpie_sel
    elif first_group_id:
        selected = first_group_id
    elif first_cred_model_id:
        selected = first_cred_model_id
    elif magpie_sel and (not models or magpie_sel in seen_ids):
        selected = magpie_sel
    elif ext_models:
        selected = str(ext_models[0]["id"])
    elif models:
        selected = str(models[0]["id"])
    else:
        selected = spine_sel or magpie_sel

    has_native = bool(native_models) or bool(groups) or bool(gw.get("running"))
    error = None if (has_native or ext_models) else ext.get("error")
    return {
        "selected": selected,
        "models": models,
        "groups": groups,
        "providers": native_providers,
        "gateway": gw,
        "spine_gateway": gw,
        "native_count": native_count,
        "error": error,
    }


discover_merged = discover_all
