from __future__ import annotations

ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <title>Example Corp (EXM) (10-Q)</title>
    <id>urn:example:filing</id>
    <updated>2026-08-05T12:00:00Z</updated>
    <category term="10-Q" />
    <link href="https://www.sec.gov/Archives/example-index.html" />
  </entry>
  <entry>
    <title>Older Example Corp filing</title>
    <id>urn:example:older-filing</id>
    <updated>2026-08-05T10:00:00Z</updated>
    <category term="8-K" />
    <link href="https://www.sec.gov/Archives/older-index.html" />
  </entry>
</feed>
"""
