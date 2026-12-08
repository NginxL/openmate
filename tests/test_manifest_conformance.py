"""Check manifest defaults against Persona's configuration string formats."""

import ipaddress
import json
from pathlib import Path
import re
import unittest


EXTENSIONS = Path(__file__).resolve().parents[1] / "extensions"
# The hostname rule from nwverse/persona, server/internal/extension/schema.go at 1aeff24636c6.
_HOST_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
_HOSTNAME = re.compile(rf"(?:{_HOST_LABEL}\.)*{_HOST_LABEL}")
_DOT_ATOM = re.compile(r"[\x21-\x7e\x80-\U0010ffff]+")
_EMAIL_SPECIALS = set('()<>[]:;@\\,"')
_SCHEME_AUTHORITY = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://([^/]+)(.*)")
_BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")
_HOST_ASCII = r"""a-zA-Z0-9.!$&'()*+,;=:\[\]<>"_~\-"""
_URL_HOST = re.compile(rf"(?:[{_HOST_ASCII}\x80-\U0010ffff]|%25|%[89a-fA-F][0-9a-fA-F])+")
_URL_ZONE = re.compile(rf"[{_HOST_ASCII}\x80-\U0010ffff%]*")


def _valid_uri(value):
    # net/url.Parse checks escapes in the authority, path and fragment. It keeps the query raw.
    base, _, fragment = value.partition("#")
    if re.search(r"[\x00-\x1f\x7f]", base) or _BAD_ESCAPE.search(fragment):
        return False
    match = _SCHEME_AUTHORITY.fullmatch(base.partition("?")[0])
    if not match or _BAD_ESCAPE.search(match[2]):
        return False
    userinfo, _, host = match[1].rpartition("@")
    if not re.fullmatch(r"[a-zA-Z0-9._:~!$&'()*+,;=%@-]*", userinfo) or _BAD_ESCAPE.search(userinfo):
        return False
    if not host.startswith("["):
        _, colon, port = host.rpartition(":")
        return bool(_URL_HOST.fullmatch(host)) and (not colon or bool(re.fullmatch(r"[0-9]*", port)))
    address, bracket, port = host.rpartition("]")
    if not bracket or not re.fullmatch(r"(?::[0-9]*)?", port):
        return False
    address, scoped, zone = address.partition("%25")
    if not scoped:
        return bool(_URL_HOST.fullmatch(host))
    # A bracketed host may have an escaped IPv6 zone identifier after %25.
    return bool(_URL_HOST.fullmatch(address) and _URL_ZONE.fullmatch(zone) and not _BAD_ESCAPE.search(zone)
                and all(re.fullmatch(rf"[ {_HOST_ASCII}%]", chr(int(escape, 16)))
                        for escape in re.findall(r"%([0-9a-fA-F]{2})", zone)))


def _is_dot_atom(value):
    return all(_DOT_ATOM.fullmatch(part) and not _EMAIL_SPECIALS.intersection(part) for part in value.split("."))


def _valid_email(value):
    # net/mail.ParseAddress must return the original string, so only a bare addr-spec qualifies.
    local, at, domain = value.partition("@")
    if not at or not _is_dot_atom(local):
        return False
    if domain.startswith("[") and domain.endswith("]") and "%" not in domain:
        try:
            ipaddress.ip_address(domain[1:-1])
            return True
        except ValueError:
            return False
    return _is_dot_atom(domain)


def _valid_machine_or_launcher(value):
    # Python also strips four ASCII separators that Go's strings.TrimSpace leaves alone.
    return bool(value) and all(not char.isspace() or char in "\x1c\x1d\x1e\x1f" for char in (value[0], value[-1]))


_FORMATS = {"machine": _valid_machine_or_launcher, "launcher": _valid_machine_or_launcher,
            "uri": _valid_uri, "email": _valid_email, "hostname": _HOSTNAME.fullmatch}


def _invalid_formatted_values(schema, value, path):
    fmt = schema.get("format")
    if fmt in _FORMATS and (not isinstance(value, str) or not _FORMATS[fmt](value)):
        yield f"{path} has invalid {fmt} value {value!r}"
    if isinstance(value, dict):
        for name, field in schema.get("properties", {}).items():
            if name in value:
                yield from _invalid_formatted_values(field, value[name], f"{path}.{name}")
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            yield from _invalid_formatted_values(schema["items"], item, f"{path}[{index}]")


def _invalid_defaults(schema, path):
    if "default" in schema:
        yield from _invalid_formatted_values(schema, schema["default"], f"{path}.default")
    for name, field in schema.get("properties", {}).items():
        yield from _invalid_defaults(field, f"{path}.{name}")
    if "items" in schema:
        yield from _invalid_defaults(schema["items"], f"{path}.items")


class ManifestConformanceTest(unittest.TestCase):
    def test_configuration_defaults_match_persona_formats(self):
        for extension in ("openmate-feishu", "openmate-wechat"):
            with self.subTest(extension=extension):
                path = EXTENSIONS / extension / "persona-extension.json"
                manifest = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(list(_invalid_defaults(manifest["configuration"], "configuration")), [])

    def test_checks_nested_fields_and_values_in_container_defaults(self):
        schema = {"properties": {
            "account": {"type": "object", "properties": {
                "email": {"type": "string", "format": "email", "default": "Name <person@example.test>"},
                "hostname": {"type": "string", "format": "hostname", "default": "server.example.test"},
            }},
            "launchers": {"type": "array", "items": {"type": "string", "format": "launcher", "default": " codex"}},
            "machines": {"type": "array", "items": {"type": "object", "properties": {
                "uri": {"type": "string", "format": "uri"},
                "machine": {"type": "string", "format": "machine"},
            }}, "default": [{"uri": "https:///missing-host", "machine": None},
                            {"uri": "https://127.0.0.1:8080/path", "machine": "example-machine"}]},
            "host": {"type": "string", "format": "hostname", "default": "bad_host"},
        }}
        self.assertEqual(list(_invalid_defaults(schema, "configuration")), [
            "configuration.account.email.default has invalid email value 'Name <person@example.test>'",
            "configuration.launchers.items.default has invalid launcher value ' codex'",
            "configuration.machines.default[0].uri has invalid uri value 'https:///missing-host'",
            "configuration.machines.default[0].machine has invalid machine value None",
            "configuration.host.default has invalid hostname value 'bad_host'",
        ])
