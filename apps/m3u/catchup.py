from urllib.parse import urlparse


def provider_catchup_template(live_url, properties):
    """Return the same-origin archive URL template and its retention in days."""
    if not isinstance(properties, dict):
        return None
    source = properties.get("catchup-source")
    if properties.get("catchup", "default") != "default" or not isinstance(source, str):
        return None
    remainder = source.replace("{utc}", "")
    if remainder == source or any(char in remainder for char in '{}"<>'):
        return None
    if any(char.isspace() or ord(char) < 32 for char in source):
        return None

    try:
        replay = urlparse(source)
        live = urlparse(live_url)
        if (
            replay.scheme not in ("http", "https")
            or not replay.hostname
            or replay.username is not None
            or replay.fragment
            or (replay.scheme, replay.hostname, replay.port)
            != (live.scheme, live.hostname, live.port)
        ):
            return None
    except ValueError:
        return None

    for key in ("timeshift", "tvg-rec", "catchup-days"):
        try:
            days = int(str(properties.get(key, "")).strip())
        except ValueError:
            continue
        if days > 0:
            return source, days
    return None
