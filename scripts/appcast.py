"""Write the Sparkle update feed for one Mac release to stdout:
appcast.py DMG PRIVATE_KEY_FILE VERSION BUILD DOWNLOAD_URL [NOTES.md [EARLIER.txt]]
MIN_MACOS (env) is the oldest macOS the build runs on, from its LSMinimumSystemVersion;
Sparkle offers the update only there.
NOTES.md is the version's "What's new": one "- " bullet per line, shown in the update window.
EARLIER.txt holds the bullets friends already saw (the last release of this version): the
window lists only the rest, with the whole version folded underneath.
The key file holds the base64 Ed25519 seed (made once, kept outside the repo).
Needs the cryptography package (pip install cryptography)."""
import base64, os, sys
from email.utils import formatdate
from xml.sax.saxutils import escape

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

dmg, key_file, version, build, url = sys.argv[1:6]
notes = ""
if len(sys.argv) > 6 and os.path.exists(sys.argv[6]):
    items = [l[2:].strip() for l in open(sys.argv[6]) if l.startswith("- ")]
    seen = set()
    if len(sys.argv) > 7 and os.path.exists(sys.argv[7]):
        seen = {l[2:].strip() for l in open(sys.argv[7]) if l.startswith("- ")}
    fresh = [i for i in items if i not in seen]
    # Lines before the first bullet are a short hello, shown above the list.
    intro = []
    for l in open(sys.argv[6]):
        if l.startswith("- "): break
        if l.strip(): intro.append(l.strip())
    lead = "".join(f"<p>{escape(l)}</p>" for l in intro)
    bullets = lambda xs: "<ul>" + "".join(f"<li>{escape(i)}</li>" for i in xs) + "</ul>"
    if items and not seen:
        notes = lead + f"<h3>What's new in {escape(version)}</h3>" + bullets(items)
    elif items:
        notes = (lead + "<h3>New in this build</h3>" + (bullets(fresh) if fresh else "<p>Small fixes.</p>")
                 + f"<details><summary>Everything in {escape(version)}</summary>" + bullets(items) + "</details>")
key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(open(key_file).read().strip()))
data = open(dmg, "rb").read()
signature = base64.b64encode(key.sign(data)).decode()

print(f"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle">
  <channel>
    <title>YMCA Booker</title>
    <item>
      <title>YMCA Booker {escape(version)} ({escape(build)})</title>
      <pubDate>{formatdate(usegmt=True)}</pubDate>
      <sparkle:version>{escape(build)}</sparkle:version>
      <sparkle:shortVersionString>{escape(version)}</sparkle:shortVersionString>
      <sparkle:minimumSystemVersion>{escape(os.environ.get("MIN_MACOS", "14.0"))}</sparkle:minimumSystemVersion>{f"""
      <description><![CDATA[{notes}]]></description>""" if notes else ""}
      <enclosure url="{escape(url)}" length="{len(data)}" type="application/octet-stream" sparkle:edSignature="{signature}"/>
    </item>
  </channel>
</rss>""")
