"""Validated, immutable rules for HTTP task admission."""
from dataclasses import dataclass
import re
import tomllib


class RouteError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class RouteRule:
    id: str
    priority: int
    topic: str
    prefix: str | None = None
    keywords: tuple[str, ...] = ()
    regex: re.Pattern | None = None

    def matches(self, text):
        if self.prefix is not None:
            return text.startswith(self.prefix)
        if self.keywords:
            return any(keyword in text for keyword in self.keywords)
        return self.regex.search(text) is not None


def parse_rules(content: bytes, names: tuple[str, ...]) -> tuple[RouteRule, ...]:
    """Higher priority wins; ties retain their order in the TOML file."""
    document = tomllib.loads(content.decode("utf-8-sig"))
    if document.keys() - {"rules"} or not isinstance(document.get("rules", []), list):
        raise ValueError("Invalid route configuration")
    rules = []
    ids = set()
    for raw in document.get("rules", []):
        if not isinstance(raw, dict) or raw.keys() - {"id", "priority", "agent", "topic", "prefix", "keywords", "regex"}:
            raise ValueError("Invalid route rule")
        rule_id = raw.get("id")
        if not isinstance(rule_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", rule_id) or rule_id in ids:
            raise ValueError("Invalid or duplicate rule id")
        ids.add(rule_id)
        priority = raw.get("priority", 0)
        if type(priority) is not int:
            raise ValueError("Invalid route priority")
        target = explicit_target(raw, names)
        if target is None:
            raise ValueError("Route target is required")
        matchers = raw.keys() & {"prefix", "keywords", "regex"}
        if len(matchers) != 1:
            raise ValueError("Exactly one route matcher is required")
        kind = next(iter(matchers))
        value = raw[kind]
        if kind == "keywords":
            if not isinstance(value, list) or not value or any(not isinstance(v, str) or not v for v in value):
                raise ValueError("Route keywords must be non-empty strings")
            rule = RouteRule(rule_id, priority, target, keywords=tuple(value))
        else:
            if not isinstance(value, str) or not value:
                raise ValueError("Route matcher must be a non-empty string")
            if kind == "prefix":
                rule = RouteRule(rule_id, priority, target, prefix=value)
            else:
                rule = RouteRule(rule_id, priority, target, regex=re.compile(value))
        rules.append(rule)
    return tuple(sorted(rules, key=lambda rule: rule.priority, reverse=True))


def explicit_target(body, names):
    for key in ("agent", "topic"):
        if key in body and (not isinstance(body[key], str) or not body[key]):
            raise RouteError("INVALID_ROUTE")
    if "agent" in body and "topic" in body and body["agent"] != body["topic"]:
        raise RouteError("CONFLICTING_ROUTE")
    target = body.get("agent", body.get("topic"))
    if target is not None and target not in names:
        raise RouteError("UNKNOWN_TOPIC")
    return target


def select_route(body, snapshot):
    target = explicit_target(body, getattr(snapshot, "topics", snapshot.names))
    if target is not None:
        return {"mode": "explicit", "topic": target}
    for rule in snapshot.routes:
        if rule.matches(body["text"]):
            return {"mode": "rule", "rule_id": rule.id, "topic": rule.topic}
    return {"mode": "default", "topic": snapshot.default_agent}
