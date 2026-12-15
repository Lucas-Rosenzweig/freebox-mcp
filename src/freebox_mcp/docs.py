"""Index of the API documentation the box serves at /doc/index.html (always matches its firmware)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

BLOCK_TAGS = {"p", "div", "dt", "dd", "li", "pre", "tr", "br", "table", "dl", "ul", "ol", "section"}
HEADING_RE = re.compile(r"^h([1-9])$")
ENDPOINT_DT_RE = re.compile(r"^(get|post|put|delete)--")


@dataclass
class Chunk:
    title: str
    text: list[str] = field(default_factory=list)

    @property
    def body(self) -> str:
        raw = "".join(self.text).replace("¶", "")
        raw = re.sub(r"[ \t\r\f\v]+", " ", raw)
        raw = re.sub(r" *\n *", "\n", raw)
        return re.sub(r"\n{2,}", "\n", raw).strip()


@dataclass
class Endpoint:
    method: str
    path: str  # normalized, e.g. "fw/redir/{redir_id}"
    section: str


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[int, str]] = []
        self.chunks: list[Chunk] = [Chunk("Introduction")]
        self.endpoints: list[Endpoint] = []
        self._heading: tuple[int, list[str]] | None = None
        self._dt: list[str] | None = None
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._skip += 1
            return
        m = HEADING_RE.match(tag)
        if m:
            self._heading = (int(m.group(1)), [])
            return
        if tag == "dt" and ENDPOINT_DT_RE.match(dict(attrs).get("id") or ""):
            self._dt = []
        if tag in BLOCK_TAGS:
            self.chunks[-1].text.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self._skip = max(0, self._skip - 1)
            return
        if self._heading and HEADING_RE.match(tag):
            level, parts = self._heading
            title = re.sub(r"\s+", " ", "".join(parts)).replace("¶", "").strip()
            self._heading = None
            while self.stack and self.stack[-1][0] >= level:
                self.stack.pop()
            self.stack.append((level, title))
            path = " > ".join(t for lvl, t in self.stack if lvl > 2) or title
            self.chunks.append(Chunk(path))
            return
        if tag == "dt" and self._dt is not None:
            text = re.sub(r"\s+", " ", "".join(self._dt)).replace("¶", "").strip()
            self._dt = None
            m = re.match(r"(GET|POST|PUT|DELETE)\s+(\S+)", text)
            if m:
                path = re.sub(r"^/?api/(v\d+|latest)/", "", m.group(2))
                self.endpoints.append(Endpoint(m.group(1), path, self.chunks[-1].title))
        if tag in BLOCK_TAGS:
            self.chunks[-1].text.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._heading:
            self._heading[1].append(data)
            return
        if self._dt is not None:
            self._dt.append(data)
        self.chunks[-1].text.append(data)


class DocIndex:
    def __init__(self, html: str):
        p = _Parser()
        p.feed(html)
        self.chunks = [(c.title, c.body) for c in p.chunks if c.body]
        seen = set()
        self.endpoints: list[Endpoint] = []
        for e in p.endpoints:
            if (e.method, e.path) not in seen:
                seen.add((e.method, e.path))
                self.endpoints.append(e)

    def search(self, query: str, max_chars: int = 12000) -> str:
        terms = [t.lower().strip("/") for t in query.split() if t.strip("/")]
        if not terms:
            return "Requête vide."
        scored = []
        for i, (title, body) in enumerate(self.chunks):
            hay = f"{title}\n{body}".lower()
            if all(t in hay for t in terms):
                head = {line.strip().lower() for line in body.split("\n", 3)[:3]}
                score = (sum(hay.count(t) for t in terms)
                         + 20 * sum(t in title.lower() for t in terms)
                         + 100 * bool(head & set(terms)))  # object definition, e.g. "PortForwardingConfig"
                scored.append((score, i))
        if not scored:
            return f"Aucune section ne contient : {', '.join(terms)}."
        scored.sort(key=lambda s: (-s[0], s[1]))
        out, used = [], 0
        for _, i in scored:
            title, body = self.chunks[i]
            piece = f"### {title}\n{body}\n"
            if used + len(piece) > max_chars:
                if not out:
                    out.append(piece[:max_chars] + "\n[…tronqué]")
                break
            out.append(piece)
            used += len(piece)
        more = len(scored) - len(out)
        if more > 0:
            out.append(f"\n({more} autre(s) section(s) correspondent : affine la requête.)")
        return "\n".join(out)

    def list_endpoints(self, contains: str = "") -> list[str]:
        c = contains.lower().strip("/")
        return [
            f"{e.method:6} {e.path}    [{e.section}]"
            for e in self.endpoints
            if not c or c in e.path.lower() or c in e.section.lower()
        ]
