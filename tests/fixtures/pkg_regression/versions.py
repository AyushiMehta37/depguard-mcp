from packaging.version import LegacyVersion, Version, parse


def is_newer(a: str, b: str) -> bool:
    return parse(a) > parse(b)


def legacy(value: str) -> LegacyVersion:
    return LegacyVersion(value)


def strict(value: str) -> Version:
    return Version(value)
