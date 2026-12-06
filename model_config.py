"""Read administrator-supplied model profiles for the existing RAG scheduler."""
import os
from pathlib import Path

import yaml


def read_model_profiles(data_dir, defaults):
    """Return profile defaults or None when the optional data/config.yaml is absent."""
    configured = os.environ.get("RAG_CONFIG_FILE")
    path = Path(configured) if configured else data_dir / "config.yaml"
    try:
        with path.open(encoding="utf-8-sig") as source:
            config = yaml.safe_load(source)
    except FileNotFoundError:
        if not configured:
            return None
        raise ValueError(f"Файл настройки моделей не найден: {path}") from None
    except (OSError, UnicodeError):
        raise ValueError(f"Не удалось прочитать файл настройки моделей: {path}") from None
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        where = f", строка {mark.line + 1}" if mark else ""
        raise ValueError(f"Некорректный YAML в файле настройки моделей {path}{where}.") from None

    if not isinstance(config, dict) or not isinstance(config.get("servers"), list):
        raise ValueError("Файл настройки моделей должен содержать список servers.")
    if set(config) - {"version", "servers", "default_embedding_model", "default_response_model"}:
        raise ValueError("Файл настройки моделей содержит неизвестные поля.")
    if str(config.get("version", "1.0")) not in ("1", "1.0"):
        raise ValueError("Неподдерживаемая версия файла настройки моделей.")
    if len(config["servers"]) > 32:
        raise ValueError("В файле настройки моделей допускается до 32 серверов.")

    embedding = config.get("default_embedding_model", defaults["embedding_model"])
    chat = config.get("default_response_model", defaults["chat_model"])
    profiles = []
    for i, server in enumerate(config["servers"], 1):
        if not isinstance(server, dict):
            raise ValueError(f"Сервер {i} в файле настройки моделей должен быть объектом.")
        common = ("name", "enabled", "priority", "days", "timezone", "chat_mode", "max_tokens")
        if set(server).difference(common, {"address", "status", "active_hours", "concurrent_requests",
                                           "response_model", "embedding_model", "api_key", "mineru_address",
                                           "mineru_model", "mineru_api_key", "mineru_tier", "mineru_concurrency",
                                           "embedding_concurrency", "chat_concurrency"}):
            raise ValueError(f"Сервер {i} в файле настройки моделей содержит неизвестные поля.")
        # A recorded online/offline status is observational. Availability is checked by real requests.
        hours = server.get("active_hours", "00:00-23:59")
        if not isinstance(hours, str) or hours.count("-") != 1:
            raise ValueError(f"Для сервера {i} укажите active_hours в формате ЧЧ:ММ-ЧЧ:ММ.")
        start, end = hours.split("-")
        if not start or not end:
            raise ValueError(f"Для сервера {i} укажите обе границы active_hours.")
        if hours == "00:00-23:59":
            start = end = ""
        profile = {key: server[key] for key in common if key in server}
        profile.update(base_url=str(server.get("address") or ""), concurrency=server.get("concurrent_requests", 1),
                       start=start, end=end, mineru_url=str(server.get("mineru_address", "")),
                       mineru_model=str(server.get("mineru_model", "")))
        if "api_key" in server:
            profile["api_key"] = str(server["api_key"])
        for source_key, target_key, default in (("embedding_model", "embedding_model", embedding),
                                                 ("response_model", "chat_model", chat)):
            value = server.get(source_key, "use_default")
            profile[target_key] = default if value == "use_default" else value
        profile.update({key: server[key] for key in
                        ("embedding_concurrency", "chat_concurrency", "mineru_api_key", "mineru_tier",
                         "mineru_concurrency") if key in server})
        profiles.append(profile)
    return {"embedding_model": embedding, "chat_model": chat, "profiles": profiles}
