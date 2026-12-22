"""A small, safe Markdown renderer for run results and comments.

The text is model output or free user input, so it is never trusted: every
character is HTML-escaped first, and only a fixed set of tags is added on top
(paragraphs, lists, headings, tables, bold, italic, code, http(s) links and
bare http(s) addresses). Nothing from the input can become a tag or an
attribute other than a checked link target. A code span that names a file of
the task's run becomes a link to it when the caller passes `files`
(runfiles.linker): the address it gives is escaped here.

Every pattern runs in linear time (no part of a match can scan past the
character that would start the next attempt), and very long text is shown as
plain escaped text: a run's output must never be able to hang the page.
"""

import html
import re

from markupsafe import Markup

FENCE = re.compile(r"^\s*```")
HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*)$")
BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
NUMBERED = re.compile(r"^\s*\d{1,3}[.)]\s+(.*)$")
RULE = re.compile(r"^\s*([-*_])\s*(\1\s*){2,}$")
# The line under a table's head: cells of dashes, with colons for alignment.
TABLE_RULE = re.compile(r"^\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?$")  # matched against a stripped line
TABLE_COLUMNS = 30

# Above this many characters the text is shown as is, without formatting.
PLAIN_LIMIT = 40000

CODE = re.compile(r"`([^`\n]+)`")
# Neither the label nor the address may contain `[`, so an unclosed `[` or an
# unclosed address stops at the next `[` instead of scanning to the line end.
LINK = re.compile(r"\[([^\[\]\n]+)\]\((https?://[^\s()<>\[\]]+)\)")
# A bare http(s) address. It runs on already-escaped text, so a quote or angle
# bracket shows up as an entity and ends the address there.
BARE_URL = re.compile(r"https?://(?:(?!&quot;|&#x27;|&lt;|&gt;)[^\s\x00*])+")
ENTITY_END = re.compile(r"&(?:#x?\w+|\w+);$")
ENTITY_MAX = 12  # the longest entity `html.escape` writes is `&quot;`
BOLD = re.compile(r"\*\*(?=\S)([^*\n]+?)(?<=\S)\*\*")
ITALIC = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])")
FILE_LINK = re.compile(r"<a [^>]*>(.*)</a>")  # what `code` makes of a span that names a file
STASH = re.compile("\x00(\\d+)\x00")
# A list item that starts with a file name written without backticks
# (`- report.md (texts for the channel)`): the name, with an extension, up to
# a space or punctuation. Only the start of a list item is read this way, so a
# word with a dot in running text never turns into a link by accident.
LEADING_FILE = re.compile(r"([\w@~./-]*\w\.[A-Za-z0-9]{1,10})(?=$|[\s,:;)])")


def autolink(match: re.Match[str]) -> str:
    """Link a bare address, leaving the punctuation that ends a sentence (or
    closes a bracket the address was not opened in) outside the link."""
    url, tail = match.group(0), ""
    opened, closed = url.count("("), url.count(")")
    while url:
        last = url[-1]
        if last == ")" and opened >= closed:
            break
        if last == ";" and ENTITY_END.search(url[-ENTITY_MAX:]):
            break
        if last not in ".,:;!?)":
            break
        if last == ")":
            closed -= 1
        url, tail = url[:-1], last + tail
    if not re.fullmatch(r"https?://[^/?#\s]+.*", url):
        return match.group(0)
    return f'<a href="{url}" rel="noopener noreferrer" target="_blank">{url}</a>{tail}'


def inline(text: str, files=None) -> str:
    """Escape, then add inline markup. Code spans and links are set aside
    first so nothing inside them is formatted twice."""
    kept: list[str] = []

    def code(match: re.Match[str]) -> str:
        span = f"<code>{match.group(1)}</code>"
        target = files(html.unescape(match.group(1))) if files else None
        if not target:
            return keep(span)
        return keep(f'<a class="file-link" href="{html.escape(target, quote=True)}">{span}</a>')

    def keep(markup: str) -> str:
        kept.append(markup)
        return f"\x00{len(kept) - 1}\x00"

    def label(text: str) -> str:
        """A link's words; a code span in them is set aside already, and a file link gives only its name."""
        return STASH.sub(lambda m: FILE_LINK.sub(r"\1", kept[int(m.group(1))]), text)

    text = html.escape(text.replace("\x00", ""), quote=True)
    text = CODE.sub(code, text)
    text = LINK.sub(
        lambda m: keep(
            f'<a href="{m.group(2)}" rel="noopener noreferrer" target="_blank">{label(m.group(1))}</a>'
        ),
        text,
    )
    text = BARE_URL.sub(lambda m: keep(autolink(m)), text)
    text = BOLD.sub(r"<strong>\1</strong>", text)
    text = ITALIC.sub(r"<em>\1</em>", text)
    return STASH.sub(lambda m: kept[int(m.group(1))], text)


def file_item(text: str, files=None) -> str:
    """A list item whose first word names a file of the run gets that word
    as a code span, so it becomes a link like a name in backticks."""
    found = LEADING_FILE.match(text) if files else None
    if found is None or not files(found.group(1)):
        return text
    return f"`{found.group(1)}`{text[found.end():]}"


def cells(line: str) -> list[str]:
    """The cells of one table row. `\\|` is a bar inside a cell."""
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [cell.replace("\x01", "|").strip() for cell in line.replace("\\|", "\x01").split("|")]


def table(head: list[str], rows: list[list[str]], files=None) -> str:
    width = len(head)
    out = ["<div class=\"md-table\"><table><thead><tr>"]
    out += [f"<th>{inline(cell, files)}</th>" for cell in head]
    out.append("</tr></thead><tbody>")
    for row in rows:
        row = (row + [""] * width)[:width]
        out.append("<tr>" + "".join(f"<td>{inline(cell, files)}</td>" for cell in row) + "</tr>")
    out.append("</tbody></table></div>")
    return "".join(out)


def render(text: str | None, files=None) -> Markup:
    if text and len(text) > PLAIN_LIMIT:
        return Markup("<pre><code>" + html.escape(text, quote=True) + "</code></pre>")
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n").split("\n")
    out: list[str] = []
    paragraph: list[str] = []
    items: list[str] = []
    list_tag = ""

    def flush() -> None:
        nonlocal list_tag
        if paragraph:
            out.append("<p>" + "<br>".join(inline(line, files) for line in paragraph) + "</p>")
            paragraph.clear()
        if items:
            out.append(f"<{list_tag}>" + "".join(f"<li>{item}</li>" for item in items) + f"</{list_tag}>")
            items.clear()
        list_tag = ""

    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if FENCE.match(line):
            flush()
            block = []
            while index < len(lines) and not FENCE.match(lines[index]):
                block.append(lines[index])
                index += 1
            index += 1  # the closing fence, if any
            out.append("<pre><code>" + html.escape("\n".join(block), quote=True) + "</code></pre>")
            continue
        if not line.strip():
            flush()
            continue
        if "|" in line and index < len(lines) and "|" in lines[index] and TABLE_RULE.match(lines[index].strip()):
            head = cells(line)
            if 1 < len(head) <= TABLE_COLUMNS and len(cells(lines[index])) == len(head):
                flush()
                index += 1
                rows = []
                while index < len(lines) and "|" in lines[index] and lines[index].strip():
                    rows.append(cells(lines[index]))
                    index += 1
                out.append(table(head, rows, files))
                continue
        if RULE.match(line):
            flush()
            out.append("<hr>")
            continue
        heading = HEADING.match(line)
        if heading:
            flush()
            level = min(len(heading.group(1)) + 2, 5)  # never larger than the page's own h2
            out.append(f"<h{level}>{inline(heading.group(2).strip(), files)}</h{level}>")
            continue
        bullet, numbered = BULLET.match(line), NUMBERED.match(line)
        if bullet or numbered:
            tag = "ul" if bullet else "ol"
            if paragraph or (items and list_tag != tag):
                flush()
            list_tag = tag
            items.append(inline(file_item((bullet or numbered).group(1), files), files))
            continue
        if items and line.startswith((" ", "\t")):
            items[-1] += "<br>" + inline(line.strip(), files)  # a wrapped list item
            continue
        if items:
            flush()
        paragraph.append(line.strip())
    flush()
    return Markup("".join(out))
