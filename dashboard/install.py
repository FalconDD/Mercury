"""Install the personal dashboard extension into a compatible Control Room checkout."""

import argparse
from pathlib import Path


def install(root):
    personal = root / "personal"
    public = personal / "public"
    updates = {}

    def extend(path, before, after):
        text = updates.get(path, path.read_text())
        if after in text:
            return
        if text.count(before) != 1:
            raise SystemExit(f"Unsupported dashboard version in {path}")
        updates[path] = text.replace(before, after)

    extend(
        personal / "host.py",
        "/api/mercury-settings/(cores|select)",
        "/api/mercury-settings/(cores|select|bridges)",
    )
    extend(
        personal / "host.py",
        '            if action == "cores":',
        """            if action == "bridges":
                if not getattr(self.server, "personal_dashboard", False) or self.command not in ("GET", "POST"):
                    raise KeyError(action)
                data = self.body(("action",), ("platform", "settings")) if self.command == "POST" else None
                status, payload = mercury_settings._request(
                    url, self.command, "/settings/bridges", cookie, pairing.host, data)
            elif action == "cores":""",
    )
    extend(
        personal / "mercury_settings.py",
        "    connection = _connection(url)",
        """    connection = _connection(url)
    if path == "/settings/bridges":
        connection.timeout = 60""",
    )
    marker = '    <script src="/dashboard.js" defer></script>'
    if "mercury-options.js" not in (public / "index.html").read_text():
        extend(
            public / "index.html",
            marker,
            marker
            + """
    <link rel="stylesheet" href="/mercury-options.css">
    <script src="/mercury-options.js" defer></script>""",
        )
    script = '    <script src="/mercury-options.js" defer></script>'
    extend(public / "index.html", script, '    <script src="/mercury-mcp.js" defer></script>\n' + script)
    updates[public / "mercury-mcp.js"] = Path(__file__).with_name("mercury-mcp.js").read_text()
    for suffix in ("js", "css"):
        name = f"mercury-options.{suffix}"
        updates[public / name] = Path(__file__).with_name(name).read_text()
    for path, text in updates.items():
        path.write_text(text)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("control_room", type=Path)
    install(parser.parse_args().control_room)
