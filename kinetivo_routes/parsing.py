"""Safe parsing of Incyclist route XML (``<gpx-import>``) and GPX tracks.

Both are untrusted input. We parse with defusedxml (no DTDs, no external
entities, no entity expansion). Incyclist XML files commonly use HTML named
entities such as ``&auml;`` that are not valid XML; those are rewritten to
numeric character references *before* parsing, from a fixed table, so no
DTD is ever needed.
"""

from __future__ import annotations

import html.entities
import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from xml.etree.ElementTree import Element

import defusedxml.ElementTree as SafeET
from defusedxml import DefusedXmlException

MAX_XML_BYTES = 2 * 1024 * 1024
MAX_GPX_BYTES = 100 * 1024 * 1024
ASCENT_HYSTERESIS_M = 0.5
PROFILE_POINTS = 400

_XML_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}
_ENTITY_RE = re.compile(rb"&([A-Za-z][A-Za-z0-9]{1,31});")
_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
_LICENSE_RE = re.compile(r"\bCC[\s-]*(0|BY(?:[\s-]*(?:NC|SA|ND))*)[\s-]*(\d\.\d)\b", re.I)
_DOMAIN_RE = re.compile(r"\b(?:https?://)?((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,})(/[^\s]*)?", re.I)


class ParseError(ValueError):
    """Input file is not acceptable. Message is shown to the admin (German)."""


def _replace_html_entities(data: bytes) -> bytes:
    def repl(m: re.Match) -> bytes:
        name = m.group(1).decode("ascii")
        if name in _XML_ENTITIES:
            return m.group(0)
        cp = html.entities.name2codepoint.get(name)
        if cp is None:
            return m.group(0)  # left as is; the parser rejects it
        return f"&#{cp};".encode("ascii")

    return _ENTITY_RE.sub(repl, data)


def _parse_xml(data: bytes, what: str) -> Element:
    if b"<!DOCTYPE" in data[:4096].upper() or b"<!ENTITY" in data.upper():
        raise ParseError(f"{what}: DOCTYPE/ENTITY-Deklarationen sind nicht erlaubt.")
    try:
        return SafeET.fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException as exc:
        raise ParseError(f"{what}: unsichere XML-Konstrukte ({type(exc).__name__}).") from exc
    except SafeET.ParseError as exc:
        raise ParseError(f"{what}: kein gültiges XML ({exc}).") from exc


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el: Element, name: str) -> Element | None:
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _text(el: Element, name: str) -> str:
    c = _child(el, name)
    return (c.text or "").strip() if c is not None else ""


def clean_text(value: str) -> str:
    """Incyclist texts contain a literal backslash-n for line breaks."""
    value = value.replace("\\n", "\n")
    lines = [ln.strip() for ln in value.splitlines()]
    return "\n".join(lines).strip()


def safe_relpath(value: str) -> str:
    """A file reference from the XML: relative, no traversal."""
    v = value.strip().replace("\\", "/")
    if not v or v.startswith("/") or re.match(r"^[A-Za-z]:", v) or "://" in v:
        raise ParseError(f"Ungültiger Dateiverweis im XML: {value!r}")
    parts = [p for p in v.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ParseError(f"Ungültiger Dateiverweis im XML: {value!r}")
    return "/".join(parts)


@dataclass
class InfoText:
    distance_m: float
    texts: dict[str, str]

    def as_dict(self) -> dict:
        return {"distance_m": self.distance_m, "texts": self.texts}


@dataclass
class IncyclistRoute:
    name: str
    source_id: str
    country: str
    title: str
    video_file: str
    gpx_file: str
    framerate: float | None
    start_frame: int | None
    end_frame: int | None
    infos: list[InfoText] = field(default_factory=list)


def _num(value: str, kind, what: str):
    if value == "":
        return None
    try:
        n = kind(float(value)) if kind is int else float(value)
    except ValueError as exc:
        raise ParseError(f"XML: {what} ist keine Zahl ({value!r}).") from exc
    if isinstance(n, float) and not math.isfinite(n):
        raise ParseError(f"XML: {what} ist keine endliche Zahl.")
    return n


def parse_incyclist_xml(data: bytes, xml_filename: str = "route.xml") -> IncyclistRoute:
    if len(data) > MAX_XML_BYTES:
        raise ParseError("XML-Datei ist zu groß.")
    root = _parse_xml(_replace_html_entities(data), "XML")
    if _local(root.tag) != "gpx-import":
        raise ParseError(
            f"XML: Wurzelelement <{_local(root.tag)}> wird nicht unterstützt, erwartet <gpx-import>."
        )
    name = _text(root, "name") or xml_filename.rsplit(".", 1)[0]
    title_el = _child(root, "title")
    title = ""
    if title_el is not None:
        title = (title_el.text or "").strip() or title_el.get("de") or title_el.get("en") or ""
        if not title and title_el.attrib:
            title = next(iter(title_el.attrib.values()))
    title = clean_text(title) or name
    country = _text(root, "country").upper()
    if country and not _COUNTRY_RE.match(country):
        raise ParseError(f"XML: Ländercode {country!r} ist ungültig.")
    video = _text(root, "video-file-path")
    if not video:
        raise ParseError("XML: <video-file-path> fehlt.")
    gpx = _text(root, "gpx-file-path") or re.sub(r"\.xml$", ".gpx", xml_filename, flags=re.I)
    infos: list[InfoText] = []
    infos_el = _child(root, "informations")
    if infos_el is not None:
        for inf in infos_el:
            if _local(inf.tag) != "information":
                continue
            dist = _num(inf.get("distance", "0"), float, "information/@distance") or 0.0
            texts = {k: clean_text(v) for k, v in inf.attrib.items() if k != "distance" and v.strip()}
            infos.append(InfoText(distance_m=dist, texts=texts))
    infos.sort(key=lambda i: i.distance_m)
    framerate = _num(_text(root, "framerate"), float, "framerate")
    if framerate is not None and not (1 <= framerate <= 240):
        raise ParseError("XML: framerate ist unplausibel.")
    return IncyclistRoute(
        name=clean_text(name)[:200],
        source_id=_text(root, "id")[:100],
        country=country,
        title=title[:200],
        video_file=safe_relpath(video),
        gpx_file=safe_relpath(gpx),
        framerate=framerate,
        start_frame=_num(_text(root, "start-frame"), int, "start-frame"),
        end_frame=_num(_text(root, "end-frame"), int, "end-frame"),
        infos=infos,
    )


@dataclass
class LicenseGuess:
    license: str = ""
    source_name: str = ""
    source_url: str = ""
    attribution: str = ""


def guess_license(infos: list[InfoText]) -> LicenseGuess:
    """Find license, source and attribution in the info texts."""
    g = LicenseGuess()
    for info in infos:
        for lang in ("en", "de", *info.texts.keys()):
            text = info.texts.get(lang, "")
            m = _LICENSE_RE.search(text)
            if not m:
                continue
            kind = re.sub(r"[\s-]+", "-", m.group(1).upper())
            g.license = f"CC {kind} {m.group(2)}"
            g.attribution = text
            d = _DOMAIN_RE.search(text)
            if d:
                g.source_name = d.group(1).lower()
                g.source_url = "https://" + d.group(1).lower() + (d.group(2) or "")
            return g
    return g


@dataclass
class TrackPoint:
    lat: float
    lon: float
    ele: float | None
    time: datetime | None


@dataclass
class GpxStats:
    point_count: int
    distance_m: float
    ascent_m: float
    descent_m: float
    min_ele_m: float | None
    max_ele_m: float | None
    duration_s: float | None
    start_lat: float
    start_lon: float
    profile: list[list[float]]


def _parse_time(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_gpx(data: bytes) -> list[TrackPoint]:
    if len(data) > MAX_GPX_BYTES:
        raise ParseError("GPX-Datei ist zu groß.")
    root = _parse_xml(_replace_html_entities(data), "GPX")
    if _local(root.tag) != "gpx":
        raise ParseError("GPX: Wurzelelement <gpx> fehlt.")
    points: list[TrackPoint] = []
    for el in root.iter():
        tag = _local(el.tag)
        if tag not in ("trkpt", "rtept"):
            continue
        try:
            lat = float(el.get("lat", "nan"))
            lon = float(el.get("lon", "nan"))
        except ValueError as exc:
            raise ParseError("GPX: Koordinate ist keine Zahl.") from exc
        if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
            raise ParseError("GPX: ungültige Koordinate.")
        ele_txt = _text(el, "ele")
        ele = None
        if ele_txt:
            try:
                ele = float(ele_txt)
            except ValueError as exc:
                raise ParseError("GPX: Höhe ist keine Zahl.") from exc
            if not math.isfinite(ele) or not (-500 <= ele <= 9000):
                raise ParseError("GPX: unplausible Höhe.")
        points.append(TrackPoint(lat, lon, ele, _parse_time(_text(el, "time"))))
    # Prefer track points; route points only if there is no track.
    if len(points) < 2:
        raise ParseError("GPX: weniger als zwei Punkte.")
    return points


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def climb(elevations: list[float], threshold: float = ASCENT_HYSTERESIS_M) -> tuple[float, float]:
    """Ascent and descent with a small hysteresis so sensor noise below
    ``threshold`` metres does not add up."""
    if not elevations:
        return 0.0, 0.0
    ascent = descent = 0.0
    ref = elevations[0]
    for e in elevations[1:]:
        d = e - ref
        if d >= threshold:
            ascent += d
            ref = e
        elif d <= -threshold:
            descent -= d
            ref = e
    return ascent, descent


def gpx_stats(points: list[TrackPoint]) -> GpxStats:
    cum = [0.0]
    for a, b in zip(points, points[1:]):
        cum.append(cum[-1] + haversine_m(a.lat, a.lon, b.lat, b.lon))
    eles = [p.ele for p in points if p.ele is not None]
    ascent, descent = climb(eles)
    times = [p.time for p in points if p.time is not None]
    duration = None
    if len(times) >= 2:
        try:
            duration = (times[-1] - times[0]).total_seconds()
        except TypeError:  # naive vs aware timestamps
            duration = None
    profile: list[list[float]] = []
    with_ele = [(cum[i], p.ele) for i, p in enumerate(points) if p.ele is not None]
    if with_ele:
        step = max(1, math.ceil(len(with_ele) / PROFILE_POINTS))
        sample = with_ele[::step]
        if sample[-1] is not with_ele[-1]:
            sample.append(with_ele[-1])
        profile = [[round(d, 1), round(e, 1)] for d, e in sample]
    return GpxStats(
        point_count=len(points),
        distance_m=round(cum[-1], 1),
        ascent_m=round(ascent, 1),
        descent_m=round(descent, 1),
        min_ele_m=min(eles) if eles else None,
        max_ele_m=max(eles) if eles else None,
        duration_s=duration,
        start_lat=points[0].lat,
        start_lon=points[0].lon,
        profile=profile,
    )
