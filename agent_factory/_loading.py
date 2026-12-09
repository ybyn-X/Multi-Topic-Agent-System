"""Resolve Python references declared in an agent's config.toml."""

from importlib import import_module
from inspect import signature
from typing import Any, TypeVar

import httpx
from langchain_core.language_models import BaseChatModel

T = TypeVar("T")


def load_symbol(reference: str) -> Any:
    module, separator, attribute = reference.partition(":")
    if not separator or not module or not attribute:
        raise ValueError(f"Expected module:attribute, got {reference!r}")
    try:
        return getattr(import_module(module), attribute)
    except (ImportError, AttributeError) as exc:
        raise ValueError(f"Cannot load component {reference!r}: {exc}") from exc


def construct(spec: dict[str, Any], expected_type: type[T]) -> T:
    options = spec.copy()
    ref = options.pop("ref")
    constructor = load_symbol(ref)
    if issubclass(expected_type, BaseChatModel):
        parameters = signature(constructor).parameters
        client_types = {"http_client": httpx.Client, "http_async_client": httpx.AsyncClient}
        supported = client_types.keys() & parameters.keys()
        if supported:
            proxy = options.get("openai_proxy")
            if "openai_proxy" in parameters:
                # The proxy is already applied to our clients. ChatOpenAI rejects
                # both settings together and otherwise reads OPENAI_PROXY itself.
                options["openai_proxy"] = None
            for name in supported:
                if options.get(name) is None:
                    options[name] = client_types[name](trust_env=False, proxy=proxy)
    instance = constructor(**options)
    if not isinstance(instance, expected_type):
        raise TypeError(f"{ref} must construct a {expected_type.__name__}")
    return instance
