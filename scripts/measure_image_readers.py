"""Draw every cell of the image inventory with Chrome, Firefox and Pillow, as
uploaded and as stored, and write ADR-0111's inventory table from what they
show, with the sentence that counts its decisions (task 18ed24d1).

    uv run python scripts/measure_image_readers.py [--write] [--json PATH]

The cells are ``CELLS`` in ``core/tests/test_storable_inventory.py``; each is
stored with ``make_storable`` from this tree. A page served on 127.0.0.1
draws each file on a canvas through an ``<img>`` (size and five pixels) and
through ``ImageDecoder`` (repetition count, frame count, the first frames'
size, duration and a pixel); Pillow opens each file and applies
``ImageOps.exif_transpose``. ``google-chrome`` and ``firefox`` must be on the
path, run headless with a profile of their own that is deleted afterwards.

The exit status is 1 when any reader draws a stored file otherwise than its
source: that is the property the walk is held to, and the table is only
written when it holds. Without ``--write`` the rows are printed.

Not run by the pipeline: it needs two browsers, so the table is checked
there only for its decisions (``test_the_walk_decides_as_the_inventory_records``).
"""

from __future__ import annotations

import argparse
import base64
import http.server
import importlib.util
import io
import json
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import textwrap
import threading
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parents[1]
CELLS_MODULE = ROOT / "core/tests/test_storable_inventory.py"
TOLERANCE = 8  # a channel of a re-encoded JPEG moves by a few units

PAGE = r"""<!doctype html><html><body><script>
const ITEMS = %s;
function bytes(b64) { return Uint8Array.from(atob(b64), c => c.charCodeAt(0)); }
function points(w, h) {
  return [[1,1],[w-2,1],[1,h-2],[w-2,h-2],[Math.floor(w/4),Math.floor(h/4)]];
}
async function still(b64, mime) {
  const img = new Image();
  img.src = URL.createObjectURL(new Blob([bytes(b64)], {type: mime}));
  try { await img.decode(); } catch (e) { return 'fails'; }
  const w = img.naturalWidth, h = img.naturalHeight;
  const canvas = document.createElement('canvas'); canvas.width = w; canvas.height = h;
  const cx = canvas.getContext('2d'); cx.drawImage(img, 0, 0);
  return w + 'x' + h + ' ' + points(w, h).map(([x, y]) =>
    Array.from(cx.getImageData(x, y, 1, 1).data).join(',')).join(' ');
}
async function moving(b64, mime) {
  try {
    const decoder = new ImageDecoder({data: bytes(b64), type: mime});
    await decoder.completed; await decoder.tracks.ready;
    const track = decoder.tracks.selectedTrack;
    const parts = ['rep=' + track.repetitionCount, 'frames=' + track.frameCount];
    for (let i = 0; i < Math.min(track.frameCount, 3); i++) {
      const frame = (await decoder.decode({frameIndex: i})).image;
      const canvas = document.createElement('canvas');
      canvas.width = frame.displayWidth; canvas.height = frame.displayHeight;
      const cx = canvas.getContext('2d'); cx.drawImage(frame, 0, 0);
      parts.push('f' + i + ':' + frame.displayWidth + 'x' + frame.displayHeight + ' d=' +
        (frame.duration / 1000) + ' px=' + Array.from(cx.getImageData(1, 1, 1, 1).data).join(','));
      frame.close();
    }
    return parts.join(' ');
  } catch (e) { return 'fails'; }
}
(async () => {
  const out = {};
  for (const item of ITEMS) {
    out[item.id] = {};
    for (const [name, b64] of Object.entries(item.files)) {
      let seen = await still(b64, item.mime);
      if (item.animated) seen += ' | ' + await moving(b64, item.mime);
      out[item.id][name] = seen;
    }
  }
  await fetch('/result', {method: 'POST', body: JSON.stringify({agent: navigator.userAgent, out})});
})();
</script></body></html>"""

MIME = {b"\x89P": "image/png", b"\xff\xd8": "image/jpeg", b"GI": "image/gif", b"RI": "image/webp"}


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_cells() -> Any:
    return _load_module("inventory_cells", CELLS_MODULE)


def _browsers(items: list[dict[str, Any]]) -> dict[str, dict[str, dict[str, str]]]:
    page = (PAGE % json.dumps(items)).encode()
    result: dict[str, Any] = {}
    arrived = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            result["last"] = json.loads(body)
            self.send_response(200)
            self.end_headers()
            arrived.set()

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    commands = {
        "chrome": ["google-chrome", "--headless=new", "--disable-gpu", "--no-first-run"],
        "firefox": ["firefox", "--headless", "--no-remote"],
    }
    seen: dict[str, dict[str, dict[str, str]]] = {}
    for name, command in commands.items():
        profile = tempfile.mkdtemp()
        own = [f"--user-data-dir={profile}"] if name == "chrome" else ["--profile", profile]
        arrived.clear()
        process = subprocess.Popen([*command, *own, url], stderr=subprocess.DEVNULL)  # noqa: S603  # a fixed browser and a local URL
        try:
            if not arrived.wait(600):
                raise SystemExit(f"{name} drew nothing in ten minutes")
        finally:
            process.terminate()
            process.wait(30)
            shutil.rmtree(profile, ignore_errors=True)
        seen[name] = result.pop("last")["out"]
        print(name, version(name), file=sys.stderr)
    server.shutdown()
    return seen


def version(name: str) -> str:
    binary = "google-chrome" if name == "chrome" else "firefox"
    return subprocess.run([binary, "--version"], capture_output=True, text=True).stdout.strip()  # noqa: S603  # a fixed binary


def _pillow(data: bytes, animated: bool) -> str:
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            turned = ImageOps.exif_transpose(im)
            w, h = turned.size
            rgba = turned.convert("RGBA")
            points = [(1, 1), (w - 2, 1), (1, h - 2), (w - 2, h - 2), (w // 4, h // 4)]
            seen = f"{w}x{h} " + " ".join(",".join(map(str, rgba.getpixel(p))) for p in points)  # type: ignore[arg-type]
            if animated:
                frames = int(getattr(im, "n_frames", 1))
                loop = im.info.get("loop")
                parts = [f"loop={loop}", f"frames={frames}"]
                for index in range(min(frames, 3)):
                    im.seek(index)
                    im.load()
                    pixel = ",".join(map(str, im.convert("RGBA").getpixel((1, 1))))  # type: ignore[arg-type]
                    parts.append(f"f{index} d={int(im.info.get('duration', 0) or 0)} px={pixel}")
                seen += " | " + " ".join(parts)
            return seen
    except Exception:  # a reader that cannot open a file is what is measured
        return "fails"


def _near(a: str, b: str) -> bool:
    """The same view, but for a few units in any channel. A loop count is
    nothing to see in a picture of one frame: Pillow keeps one read from an
    acTL after the picture, which no reader animates."""
    if a == b:
        return True
    if "frames=1 " in a and "frames=1 " in b:
        a, b = (re.sub(r"(rep|loop)=\S+ ", "", view) for view in (a, b))
    left, right = a.split(), b.split()
    if len(left) != len(right):
        return False
    for x, y in zip(left, right, strict=True):
        if x == y:
            continue
        x, y = x.removeprefix("px="), y.removeprefix("px=")
        try:
            pairs = zip(x.split(","), y.split(","), strict=True)
            if not all(abs(int(p) - int(q)) <= TOLERANCE for p, q in pairs) or "," not in x:
                return False
        except ValueError:
            return False
    return True


def _orientation(view: str) -> str:
    match = re.match(r"(\d+)x(\d+) (\d+),\d+,(\d+)", view)
    if not match:
        return "fails" if view.startswith("fails") else "?"
    w, h, red, blue = map(int, match.groups())
    left_red = red > 150 and blue < 100
    if (w, h) == (16, 8):
        return "none" if left_red else "applies 3"
    return "applies 6" if left_red else "applies 8"


def _loop(view: str, pillow: bool) -> str:
    if " | " not in view:
        return "fails"
    moving = view.split(" | ", 1)[1]
    if moving.startswith("fails"):
        return "draws a still" if not view.startswith("fails") else "fails"
    frames = re.search(r"frames=(\d+)", moving)
    count = re.search(r"(rep|loop)=(\S+)", moving)
    said = f"{count.group(1)} {count.group(2)}" if count else "?"
    return said + (
        ""
        if frames and frames.group(1) == "2"
        else f", {frames.group(1) if frames else '?'} frames"
    )


def describe(item: Any, reader: str, source: str, plain: str | None) -> str:
    if item.reading == "orientation":
        return _orientation(source)
    if item.reading == "loop":
        return _loop(source, reader == "pillow")
    if source.startswith("fails"):
        return "fails"
    if item.reading == "effect" and plain is not None:
        return "ignores" if _near(source, plain) else "applies"
    return "draws"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true", help="rewrite the table in ADR-0111")
    parser.add_argument("--json", type=Path, help="also write every view here")
    parser.add_argument(
        "--storable",
        type=Path,
        help="store with this copy of storable.py instead, such as an earlier release's",
    )
    args = parser.parse_args()
    cells = _load_cells()
    other = _load_module("other_storable", args.storable) if args.storable else None

    def store(source: bytes) -> bytes | None:
        if other is None:
            return cells.store(source)  # type: ignore[no-any-return]  # loaded at run time
        try:
            return bytes(other.make_storable(source, max_pixels=cells.MAX_PIXELS))
        except other.ImageRefused:
            return None

    items, stored_of = [], {}
    for item in cells.CELLS:
        stored = store(item.source)
        stored_of[item.id] = stored
        files = {"source": item.source}
        if stored is not None and stored != item.source:
            files["stored"] = stored
        if item.plain is not None:
            files["plain"] = item.plain
        items.append(
            {
                "id": item.id,
                "mime": MIME[item.source[:2]],
                "animated": item.animated,
                "files": {k: base64.b64encode(v).decode() for k, v in files.items()},
            }
        )
    seen = _browsers(items)
    seen["pillow"] = {}
    for item in cells.CELLS:
        files = {"source": item.source, "plain": item.plain, "stored": stored_of[item.id]}
        seen["pillow"][item.id] = {
            k: _pillow(v, item.animated) for k, v in files.items() if v is not None
        }
    rows, broken = [], []
    for item in cells.CELLS:
        said = []
        # Readers that draw a file apart: the first view is "a", another "b".
        drawn: list[str] = []
        for reader in ("chrome", "firefox", "pillow"):
            views = seen[reader][item.id]
            text = describe(item, reader, views["source"], views.get("plain"))
            if text == "draws":
                still = views["source"].split(" | ")[0]
                group = next((i for i, v in enumerate(drawn) if _near(v, still)), None)
                if group is None:
                    drawn.append(still)
                    group = len(drawn) - 1
                text = f"draws {'abc'[group]}"
            if "stored" in views and not _near(views["stored"], views["source"]):
                text += " (stored: drawn otherwise)"
                broken.append(f"{item.id} {reader}")
            said.append(text)
        if len(drawn) == 1:
            said = [t.replace("draws a", "draws") for t in said]
        verdict = cells.decision(item.source, stored_of[item.id])
        rows.append(
            f"| `{item.id}` | {item.structure} | {item.variation} | "
            + " | ".join(said)
            + f" | {verdict} |"
        )
    if args.json:
        args.json.write_text(json.dumps(seen, indent=1), encoding="utf-8")
    if broken:
        print("drawn otherwise once stored:", *broken, sep="\n  ", file=sys.stderr)
        return 1
    table = "\n".join(rows)
    if not args.write:
        print(table)
        return 0
    adr = cells.ADR
    text = adr.read_text(encoding="utf-8")
    head = (
        "| Cell | Structure | Variation | Chrome | Firefox | Pillow | Decision |\n"
        "|---|---|---|---|---|---|---|\n"
    )
    start = text.index("<!-- inventory:begin -->") + len("<!-- inventory:begin -->\n")
    end = text.index("<!-- inventory:end -->")
    text = text[:start] + head + table + "\n" + text[end:]
    counted = cells.counts_sentence([row.rsplit("|", 2)[1].strip() for row in rows])
    start = text.index("<!-- inventory-counts:begin -->") + len("<!-- inventory-counts:begin -->\n")
    end = text.index("<!-- inventory-counts:end -->")
    text = text[:start] + textwrap.fill(counted, 75) + "\n" + text[end:]
    adr.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
