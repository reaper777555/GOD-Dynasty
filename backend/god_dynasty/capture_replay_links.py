"""Construct replay player URLs from known video identifiers."""

from __future__ import annotations

from .community_settings import PUBLIC_ORIGIN

import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlencode, urlsplit


_LINK = re.compile(r"""https://[^\s<>()\[\]{}"']+""", re.IGNORECASE)
_YOUTUBE_VIDEO = re.compile(r"[A-Za-z0-9_-]{11}")
MOMENT = re.compile(r"(?:[0-9]{1,3}|[0-9]{1,3}:[0-5][0-9]):[0-5][0-9]")
_MOMENT_RANGE = re.compile(rf"({MOMENT.pattern})(?:\s*[-–—]\s*{MOMENT.pattern})?")
_YOUTUBE_DURATION = re.compile(r"(?:([0-9]{1,3})h)?(?:([0-9]{1,5})m)?(?:([0-9]{1,7})s)?")
_TWITCH_CLIP = re.compile(r"[A-Za-z0-9_-]{5,120}")
_RUTUBE_VIDEO = re.compile(r"[0-9a-f]{32}", re.IGNORECASE)
_VK_VIDEO = re.compile(r"(-?[1-9][0-9]{0,14})_([1-9][0-9]{0,14})")
_PRIVATE_KEY = re.compile(r"[A-Za-z0-9_-]{8,128}")
_STREAMABLE_VIDEO = re.compile(r"[a-z0-9]{4,12}")
_STREAMABLE_RESERVED = {"account", "upload", "signup", "login", "pricing", "settings", "contact", "about"}
_PUBLIC_DEFAULT = PUBLIC_ORIGIN


@dataclass(frozen=True, slots=True)
class ReplayLink:
    provider: str
    url: str
    embed: str
    key: str
    moment: str | None = field(default=None, compare=False)


def replay_start_seconds(moment: str | None) -> int | None:
    """Use only the first clock in a validated, possibly historical, range."""
    match = _MOMENT_RANGE.fullmatch(moment.strip()) if isinstance(moment, str) else None
    if not match:
        return None
    seconds = 0
    for part in match[1].split(":"):
        seconds = seconds * 60 + int(part)
    return seconds


def _youtube_moment(parameters: dict[str, list[str]]) -> str | None:
    values = parameters.get("t", []) + parameters.get("start", [])
    if len(values) != 1 or not values[0]:
        return None
    value = values[0]
    if re.fullmatch(r"[0-9]{1,7}", value):
        seconds = int(value)
    elif match := _YOUTUBE_DURATION.fullmatch(value):
        hours, minutes, seconds = map(int, match.groups("0"))
        seconds += hours * 3600 + minutes * 60
    elif MOMENT.fullmatch(value):
        seconds = replay_start_seconds(value)
    else:
        return None
    if seconds is None or seconds >= 1000 * 3600:
        return None
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    prefix = f"{hours:02d}:" if hours else ""
    return f"{prefix}{minutes:02d}:{seconds:02d}"


def _query_value(parameters: dict[str, list[str]], key: str) -> str | None:
    values = parameters.get(key, [])
    return values[0] if len(values) == 1 else None


def replay_link(raw: str, *, public_origin: str = _PUBLIC_DEFAULT) -> ReplayLink | None:
    if len(raw) > 512 or "\\" in raw or any(character.isspace() or ord(character) < 32 for character in raw):
        return None
    try:
        parsed = urlsplit(raw)
        if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
                or parsed.port not in {None, 443}):
            return None
        host = parsed.hostname
        params = parse_qs(parsed.query, max_num_fields=24, keep_blank_values=True)
    except ValueError:
        return None
    path = parsed.path.strip("/").split("/")
    if host in {"youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com", "www.youtube-nocookie.com"}:
        video_id = None
        if (host == "youtu.be" and len(path) == 1
                and _YOUTUBE_VIDEO.fullmatch(path[0])):
            video_id = path[0]
        elif host != "youtu.be" and path == ["watch"]:
            video_id = _query_value(params, "v")
        elif host != "youtu.be" and len(path) == 2 and path[0] in {"embed", "shorts", "live"}:
            video_id = path[1]
        if video_id and _YOUTUBE_VIDEO.fullmatch(video_id):
            if not {"t", "start"} & params.keys() and parsed.fragment.startswith(("t=", "start=")):
                name, _, value = parsed.fragment.partition("=")
                params[name] = [value]
            moment = _youtube_moment(params) if host == "youtu.be" or path[0] in {"watch", "shorts"} else None
            return ReplayLink("youtube", f"https://www.youtube.com/watch?v={video_id}",
                              f"https://www.youtube-nocookie.com/embed/{video_id}", video_id, moment)
    elif host in {"clips.twitch.tv", "www.twitch.tv", "twitch.tv", "m.twitch.tv"}:
        slug = None
        if host == "clips.twitch.tv" and len(path) == 1:
            slug = _query_value(params, "clip") if path[0] == "embed" else path[0]
        elif len(path) == 3 and path[1] == "clip" and re.fullmatch(r"[a-zA-Z0-9_]{1,25}", path[0]):
            slug = path[2]
        parent = urlsplit(public_origin).hostname
        if slug and parent and _TWITCH_CLIP.fullmatch(slug):
            request = urlencode({"clip": slug, "parent": parent, "autoplay": "false"})
            return ReplayLink("twitch", f"https://clips.twitch.tv/{slug}",
                              f"https://clips.twitch.tv/embed?{request}", slug)
    elif host in {"rutube.ru", "www.rutube.ru"}:
        if path[:-1] in (["video"], ["shorts"], ["video", "private"], ["play", "embed"]) and _RUTUBE_VIDEO.fullmatch(path[-1]):
            video_id = path[-1].lower()
            access = _query_value(params, "p")
            if ("p" in params and (access is None or not _PRIVATE_KEY.fullmatch(access))
                    or "private" in path and access is None):
                return None
            video_path = "video/private" if access else "video"
            embed_path = f"https://rutube.ru/play/embed/{video_id}"
            query = f"?{urlencode({'p': access})}" if access else ""
            return ReplayLink("rutube", f"https://rutube.ru/{video_path}/{video_id}/{query}",
                              f"{embed_path}{'/' if access else ''}{query}", video_id)
    elif host in {"vk.com", "www.vk.com", "vkvideo.ru", "www.vkvideo.ru"}:
        if path == ["video_ext.php"]:
            owner = _query_value(params, "oid")
            video_id = _query_value(params, "id")
            identifier = f"{owner}_{video_id}" if owner and video_id else ""
        else:
            identifier = path[0].removeprefix("video") if len(path) == 1 and path[0].startswith("video") else ""
        if match := _VK_VIDEO.fullmatch(identifier):
            options = dict(zip(("oid", "id"), match.groups(), strict=True))
            if "hash" in params:
                access = _query_value(params, "hash")
                if access is None or not _PRIVATE_KEY.fullmatch(access):
                    return None
                options["hash"] = access
            embed = f"https://vkvideo.ru/video_ext.php?{urlencode(options)}"
            url = embed if "hash" in options else f"https://vkvideo.ru/video{identifier}"
            return ReplayLink("vk", url, embed, identifier)
    elif host in {"streamable.com", "www.streamable.com"}:
        if path[:-1] in ([], ["e"]) and path[-1] not in _STREAMABLE_RESERVED and _STREAMABLE_VIDEO.fullmatch(path[-1]):
            slug = path[-1]
            return ReplayLink("streamable", f"https://streamable.com/{slug}", f"https://streamable.com/e/{slug}", slug)
    return None


def replay_links(content: str, *, public_origin: str = _PUBLIC_DEFAULT) -> list[ReplayLink]:
    links: dict[tuple[str, str], ReplayLink] = {}
    for match in _LINK.finditer(content[:8_000]):
        if link := replay_link(match[0].rstrip(".,;!?"), public_origin=public_origin):
            links.setdefault((link.provider, link.key), link)
            if len(links) == 5:
                break
    return list(links.values())
