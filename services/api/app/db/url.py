import ssl
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def normalize_asyncpg_url(url: str) -> tuple[str, dict[str, object]]:
    """Strip libpq-only query params (sslmode, channel_binding) for SQLAlchemy asyncpg."""
    parts = urlsplit(url)
    scheme = "postgresql+asyncpg" if parts.scheme == "postgresql" else parts.scheme
    connect_args: dict[str, object] = {}
    filtered_params: list[tuple[str, str]] = []
    for key, val in parse_qsl(parts.query, keep_blank_values=True):
        if key == "sslmode":
            if val == "require":
                connect_args["ssl"] = "require"
            elif val == "verify-ca":
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                connect_args["ssl"] = ctx
            elif val == "verify-full":
                connect_args["ssl"] = ssl.create_default_context()
            elif val == "disable":
                connect_args["ssl"] = "disable"
            else:
                raise ValueError(f"Unsupported sslmode for asyncpg: {val}")
        elif key == "channel_binding":
            continue
        else:
            filtered_params.append((key, val))
    normalized_url = urlunsplit((scheme, parts.netloc, parts.path, urlencode(filtered_params), parts.fragment))
    return normalized_url, connect_args
