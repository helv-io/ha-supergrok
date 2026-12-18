"""SuperGrok OAuth: a SuperGrok subscription for Assist chat, voice and images."""

from __future__ import annotations

import base64
from collections.abc import Callable
from pathlib import Path
from types import MappingProxyType
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import CONF_LLM_HASS_API, CONF_PROMPT, Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    ServiceValidationError,
)
from homeassistant.helpers import (
    config_validation as cv,
)
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers import (
    llm,
    selector,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .client import GrokClient, loaded_integration_version
from .const import (
    CONF_CHAT_MODEL,
    CONF_IMAGE_MODEL,
    CONF_SELECTED_MODELS,
    DEFAULT_CHAT_MODEL,
    DEFAULT_IMAGE_MODEL,
    DEFAULT_REALTIME_MODEL,
    DOMAIN,
    LEGACY_DEFAULT_CHAT_MODEL,
    LEGACY_DEFAULT_IMAGE_MODEL,
    LOGGER,
    MODEL_IMAGE_LATEST,
    MODEL_LATEST,
    MODELS_STORE_VERSION,
    REALTIME_ENABLED,
    SERVICE_CREATE_REALTIME_SESSION,
    SERVICE_GENERATE_CONTENT,
    SERVICE_GENERATE_IMAGE,
    SUBENTRY_TYPE_AI_TASK,
    SUBENTRY_TYPE_CONVERSATION,
)
from .models import (
    build_initial_subentries,
    chat_models,
    first_image_model,
    has_realtime,
    has_voice,
    model_label,
)
from .oauth import OAuthTokens, revoke_tokens

PLATFORMS = (Platform.AI_TASK, Platform.CONVERSATION, Platform.STT, Platform.TTS)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type GrokConfigEntry = ConfigEntry[GrokClient]


def _selected(entry: ConfigEntry) -> list[str]:
    return list(entry.data.get(CONF_SELECTED_MODELS, [DEFAULT_CHAT_MODEL]))


TOKEN_KEYS = frozenset(
    {"access_token", "refresh_token", "expires_at", "token_type", "id_token"}
)


def _reload_state(entry: ConfigEntry) -> tuple[Any, ...]:
    """Everything that needs a reload when it changes. Tokens are left out."""
    data = {key: value for key, value in entry.data.items() if key not in TOKEN_KEYS}
    subentries = {
        subentry_id: (sub.subentry_type, sub.title, sub.unique_id, dict(sub.data))
        for subentry_id, sub in entry.subentries.items()
    }
    return (data, dict(entry.options), subentries)


def _tokens_match(entry: ConfigEntry, client: GrokClient) -> bool:
    """Whether the stored tokens are the ones the running client uses."""
    return (
        entry.data.get("access_token") == client.tokens.access_token
        and entry.data.get("refresh_token") == client.tokens.refresh_token
    )


def _persist(hass: HomeAssistant, entry: ConfigEntry) -> Callable[[OAuthTokens], None]:
    def _write(tokens: OAuthTokens) -> None:
        hass.config_entries.async_update_entry(entry, data={**entry.data, **tokens.as_dict()})

    return _write


IMAGE_MIME_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _image_error(key: str, filename: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={"filename": filename},
    )


def _image_message(hass: HomeAssistant, prompt: str, filenames: list[str] | None) -> dict:
    """Build a chat message with local images attached.

    Does blocking I/O, so run it in the executor. Only files inside
    allowlist_external_dirs are read, the same rule core integrations use.
    """
    if not filenames:
        return {"role": "user", "content": prompt}
    parts: list[dict] = [{"type": "text", "text": prompt}]
    for name in filenames:
        if not hass.config.is_allowed_path(name):
            raise _image_error("image_not_allowed", name)
        path = Path(name)
        if not path.is_file():
            raise _image_error("image_not_found", name)
        mime = IMAGE_MIME_TYPES.get(path.suffix.lower())
        if mime is None:
            raise _image_error("image_not_supported", name)
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        parts.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{encoded}"},
            }
        )
    return {"role": "user", "content": parts}


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the generate_content and generate_image actions."""

    def _entry_from_call(call: ServiceCall) -> GrokConfigEntry:
        entry = hass.config_entries.async_get_entry(call.data["config_entry"])
        if entry is None or entry.domain != DOMAIN:
            raise ServiceValidationError(f"Invalid SuperGrok OAuth config entry: {call.data['config_entry']}")
        return entry  # type: ignore[return-value]

    async def generate_content(call: ServiceCall) -> ServiceResponse:
        entry = _entry_from_call(call)
        client: GrokClient = entry.runtime_data
        selected = _selected(entry)
        model = call.data.get("model") or entry.data.get(CONF_CHAT_MODEL) or (
            chat_models(selected)[0] if chat_models(selected) else DEFAULT_CHAT_MODEL
        )
        message = await hass.async_add_executor_job(
            _image_message, hass, call.data["prompt"], call.data.get("image_filename")
        )
        result = await client.chat(model=model, messages=[message])
        return {"text": result.text, "model": model}

    async def generate_image(call: ServiceCall) -> ServiceResponse:
        entry = _entry_from_call(call)
        client: GrokClient = entry.runtime_data
        selected = _selected(entry)
        model = (
            call.data.get("model")
            or entry.data.get(CONF_IMAGE_MODEL)
            or first_image_model(selected)
            or DEFAULT_IMAGE_MODEL
        )
        images = await client.generate_image(
            prompt=call.data["prompt"],
            model=model,
            n=int(call.data.get("n") or 1),
            aspect_ratio=call.data.get("aspect_ratio"),
            resolution=call.data.get("resolution"),
            response_format=call.data.get("response_format") or "url",
        )
        payload = []
        for image in images:
            payload.append(
                {
                    "url": image.url,
                    "b64_json": image.b64_json,
                    "revised_prompt": image.revised_prompt,
                    "mime_type": image.mime_type,
                    "model": image.model,
                }
            )
        return {"images": payload, "model": model}

    async def create_realtime_session(call: ServiceCall) -> ServiceResponse:
        entry = _entry_from_call(call)
        if not has_realtime(_selected(entry)):
            raise ServiceValidationError("Realtime is not enabled on this SuperGrok OAuth entry")
        client: GrokClient = entry.runtime_data
        model = call.data.get("model") or DEFAULT_REALTIME_MODEL
        secret = await client.create_realtime_client_secret(
            model=model,
            expires_seconds=int(call.data.get("expires_seconds") or 600),
        )
        return {
            "value": secret.get("value"),
            "expires_at": secret.get("expires_at"),
            "websocket_url": f"wss://api.grok.com/v1/realtime?model={model}",
            "model": model,
        }

    hass.services.async_register(
        DOMAIN,
        SERVICE_GENERATE_CONTENT,
        generate_content,
        schema=vol.Schema(
            {
                vol.Required("config_entry"): selector.ConfigEntrySelector({"integration": DOMAIN}),
                vol.Required("prompt"): cv.string,
                vol.Optional("model"): cv.string,
                vol.Optional("image_filename"): vol.All(cv.ensure_list, [cv.string]),
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GENERATE_IMAGE,
        generate_image,
        schema=vol.Schema(
            {
                vol.Required("config_entry"): selector.ConfigEntrySelector({"integration": DOMAIN}),
                vol.Required("prompt"): cv.string,
                vol.Optional("model"): cv.string,
                vol.Optional("n", default=1): vol.All(vol.Coerce(int), vol.Range(min=1, max=8)),
                vol.Optional("aspect_ratio"): vol.In(
                    ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "2:1", "1:2", "auto")
                ),
                vol.Optional("resolution"): vol.In(("1k", "2k")),
                vol.Optional("response_format", default="url"): vol.In(("url", "b64_json")),
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    # Realtime is withheld from this release. Flip REALTIME_ENABLED to restore.
    if REALTIME_ENABLED:
        hass.services.async_register(
            DOMAIN,
            SERVICE_CREATE_REALTIME_SESSION,
            create_realtime_session,
            schema=vol.Schema(
                {
                    vol.Required("config_entry"): selector.ConfigEntrySelector(
                        {"integration": DOMAIN}
                    ),
                    vol.Optional("model", default=DEFAULT_REALTIME_MODEL): cv.string,
                    vol.Optional("expires_seconds", default=600): vol.All(
                        vol.Coerce(int), vol.Range(min=30, max=3600)
                    ),
                }
            ),
            supports_response=SupportsResponse.ONLY,
        )
    return True


def _models_store(hass: HomeAssistant, entry: ConfigEntry) -> Store:
    """Last good /models answer, kept outside entry data so saving never reloads."""
    return Store(hass, MODELS_STORE_VERSION, f"{DOMAIN}.models.{entry.entry_id}")


async def async_setup_entry(hass: HomeAssistant, entry: GrokConfigEntry) -> bool:
    """Set up SuperGrok OAuth from a config entry."""
    try:
        tokens = OAuthTokens.from_dict(dict(entry.data))
    except KeyError as err:
        raise ConfigEntryAuthFailed("SuperGrok OAuth tokens are missing") from err

    version = loaded_integration_version(hass)
    client = GrokClient(
        hass,
        tokens,
        persist=_persist(hass, entry),
        models_store=_models_store(hass, entry),
        version=version,
    )
    await client.async_load_models()
    try:
        await client.async_access_token()
    except ConfigEntryAuthFailed:
        raise
    except Exception as err:
        raise ConfigEntryNotReady(f"Could not refresh SuperGrok session: {err}") from err

    entry.runtime_data = client
    selected = _selected(entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    loaded_state = _reload_state(entry)

    async def _async_entry_updated(hass: HomeAssistant, entry: GrokConfigEntry) -> None:
        # A token refresh saves the client's own new tokens to entry.data, so
        # reloading would only cut off chats in progress. Tokens the client
        # does not hold come from signing in again and need a reload.
        if _reload_state(entry) == loaded_state and _tokens_match(entry, client):
            return
        await async_update_options(hass, entry)

    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    LOGGER.info(
        "SuperGrok OAuth %s ready entry=%s chat=%s voice=%s realtime=%s imagine=%s",
        version,
        entry.entry_id,
        chat_models(selected),
        has_voice(selected),
        has_realtime(selected),
        first_image_model(selected),
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: GrokConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: GrokConfigEntry) -> None:
    """Revoke the SuperGrok refresh token. Removal still succeeds if revoke fails."""
    await _models_store(hass, entry).async_remove()
    try:
        tokens = OAuthTokens.from_dict(dict(entry.data))
    except KeyError:
        return
    try:
        await revoke_tokens(async_get_clientsession(hass), tokens)
    except Exception:  # noqa: BLE001
        LOGGER.warning("Could not revoke SuperGrok tokens for %s", entry.entry_id)


async def async_update_options(hass: HomeAssistant, entry: GrokConfigEntry) -> None:
    """Reload the entry after models, options or agents change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_migrate_entry(hass: HomeAssistant, entry: GrokConfigEntry) -> bool:
    """Move v1 selected-model agents onto conversation / AI Task subentries."""
    if entry.version > 2:
        return False
    if entry.version == 1:
        _migrate_v1_subentries(hass, entry)
        hass.config_entries.async_update_entry(entry, version=2)
        LOGGER.info("Migrated SuperGrok OAuth entry %s to conversation subentries", entry.entry_id)
    if entry.version == 2 and entry.minor_version < 3:
        _migrate_to_latest(hass, entry)
        hass.config_entries.async_update_entry(entry, minor_version=3)
        LOGGER.info("SuperGrok OAuth entry %s now follows the latest Grok", entry.entry_id)
    return True


def _migrate_to_latest(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Swap the old frozen setup defaults for Latest so new releases apply.

    Only the old defaults move; any other model the user picked stays.
    """
    legacy = {
        LEGACY_DEFAULT_CHAT_MODEL: MODEL_LATEST,
        LEGACY_DEFAULT_IMAGE_MODEL: MODEL_IMAGE_LATEST,
    }

    def swap(model: Any) -> Any:
        return legacy.get(model, model) if isinstance(model, str) else model

    data = dict(entry.data)
    if isinstance(data.get(CONF_SELECTED_MODELS), list):
        swapped: list[str] = []
        for model in data[CONF_SELECTED_MODELS]:
            if swap(model) not in swapped:
                swapped.append(swap(model))
        data[CONF_SELECTED_MODELS] = swapped
    for key in (CONF_CHAT_MODEL, CONF_IMAGE_MODEL):
        if key in data:
            data[key] = swap(data[key])
    if data != dict(entry.data):
        hass.config_entries.async_update_entry(entry, data=data)

    for subentry in list(entry.subentries.values()):
        data = dict(subentry.data)
        for key in (CONF_CHAT_MODEL, CONF_IMAGE_MODEL):
            if key in data:
                data[key] = swap(data[key])
        if data == dict(subentry.data):
            continue
        title = subentry.title
        if title == model_label(LEGACY_DEFAULT_CHAT_MODEL):
            title = model_label(MODEL_LATEST)
        hass.config_entries.async_update_subentry(entry, subentry, data=data, title=title)


def _migrate_v1_subentries(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Create conversation + AI Task subentries from CONF_SELECTED_MODELS."""
    if entry.get_subentries_of_type(SUBENTRY_TYPE_CONVERSATION) or entry.get_subentries_of_type(
        SUBENTRY_TYPE_AI_TASK
    ):
        return

    selected = _selected(entry)
    prompt = entry.data.get(CONF_PROMPT, llm.DEFAULT_INSTRUCTIONS_PROMPT)
    llm_apis = entry.data.get(CONF_LLM_HASS_API, [llm.LLM_API_ASSIST])
    if isinstance(llm_apis, str):
        llm_apis = [llm_apis]

    for payload in build_initial_subentries(selected, prompt=prompt, llm_apis=llm_apis):
        data = payload["data"]
        unique_id = payload.get("unique_id")
        if not isinstance(data, dict):
            continue
        subentry = ConfigSubentry(
            data=MappingProxyType(data),
            subentry_type=str(payload["subentry_type"]),
            title=str(payload["title"]),
            unique_id=unique_id if isinstance(unique_id, str) else None,
        )
        hass.config_entries.async_add_subentry(entry, subentry)
        _remap_legacy_entity(hass, entry, subentry)


def _remap_legacy_entity(
    hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry
) -> None:
    """Keep existing conversation / AI Task entities when unique ids change."""
    if subentry.subentry_type == SUBENTRY_TYPE_CONVERSATION:
        model = subentry.data.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)
        old_unique_id = f"{entry.entry_id}_{model}"
        platform = "conversation"
    elif subentry.subentry_type == SUBENTRY_TYPE_AI_TASK:
        old_unique_id = f"{entry.entry_id}_ai_task"
        platform = "ai_task"
    else:
        return

    entity_registry = er.async_get(hass)
    entity_id = entity_registry.async_get_entity_id(platform, DOMAIN, old_unique_id)
    if entity_id is not None:
        entity_registry.async_update_entity(
            entity_id,
            config_subentry_id=subentry.subentry_id,
            new_unique_id=subentry.subentry_id,
        )

    device_registry = dr.async_get(hass)
    device = device_registry.async_get_device(identifiers={(DOMAIN, old_unique_id)})
    if device is not None:
        device_registry.async_update_device(
            device.id,
            new_identifiers={(DOMAIN, subentry.subentry_id)},
            new_config_subentry_id=subentry.subentry_id,
        )
