"""Check repository links and heading anchors in rendered Markdown."""
from html.parser import HTMLParser
from pathlib import Path
import subprocess
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.anchors = set()
        self.targets = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.anchors.add(attrs["id"])
        if tag in ("a", "img"):
            self.targets.append(attrs.get("href") or attrs.get("src"))


root = Path(__file__).resolve().parents[1]
files = {root / p for p in subprocess.check_output(
    ["git", "ls-files", "-z"], cwd=root, text=True).split("\0") if p}
pages = {}
for file in sorted(files):
    if file.suffix == ".svg":
        ET.parse(file)
    if file.suffix == ".md":
        page = Links()
        page.feed(subprocess.check_output(["pandoc", "-f", "gfm", "-t", "html5", file], text=True))
        pages[file] = page

count = 0
for file, page in pages.items():
    for target in page.targets:
        link = urlsplit(target)
        if link.scheme or link.netloc:
            continue
        path = (file.parent / unquote(link.path)).resolve() if link.path else file
        if path not in files and not any(path in f.parents for f in files):
            raise ValueError(f"{file.name}: missing {target}")
        if link.fragment and path in pages and unquote(link.fragment) not in pages[path].anchors:
            raise ValueError(f"{file.name}: unknown anchor in {target}")
        count += 1
print(f"Checked {count} local links and images in {len(pages)} documents")
