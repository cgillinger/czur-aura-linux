# Driver design (v0.1)

Goal: scan with a CZUR Aura Pro on Linux with clear, named commands, no vendor software,
no VM, no replayed captures. Output is the raw page photo plus the laser image; cropping,
flattening and colour processing are out of scope for v0.1.

## Constraints

- **Pure Python 3.10+, standard library only** (ctypes, fcntl, mmap, select, struct, os).
  No libuvc, no pyusb (isochronous streaming is not possible with pyusb), no OpenCV.
- Use the kernel `uvcvideo` driver: V4L2 for the stream, `UVCIOC_CTRL_QUERY` for the
  extension unit. No udev rule needed (the video node gets a uaccess ACL for the seated user).
- Only selectors and payload shapes documented in `protocol.md` are ever sent. The exposure
  value is clamped to 0..4000. Never send 0x18 writes, 0x19, 0x0e, 0x12 or other start-up
  writes in v0.1.

## Package `czuraura/`

- `xu.py`: the extension unit. `class ExtensionUnit(fd)` with `get(sel, n)`, `set(sel, data)`
  (both via UVCIOC_CTRL_QUERY, unit 3; GET_LEN before each call like the vendor app) and the
  named commands: `state() -> int`, `sizes() -> (page, laser)`, `capture()`, `ack()`,
  `set_exposure(v)`, `ready() -> bool`, `model() -> str` (0x1f GET only).
  Payload constants in one place with the protocol.md names.
- `v4l2.py`: minimal V4L2 MJPEG capture with mmap buffers: S_FMT (MJPG 1536x1152),
  REQBUFS (4 buffers), QUERYBUF + mmap, QBUF, STREAMON, DQBUF with `select` timeout,
  STREAMOFF, close. Yields `bytes` of each dequeued buffer (`bytesused`). ioctl numbers and
  struct layouts for x86_64 and aarch64 (64-bit) Linux; document them.
- `stills.py`: pure functions. `find_still(buffers, size) -> bytes | None` (search for
  `FF D8 FF E1` at offset o with `FF D9` at o+size-2; newest buffer first); a small ring that
  keeps the last N buffers larger than 200 000 bytes.
- `device.py`: `find_device() -> str` (the `/dev/videoN` whose USB ids are 04fc:1101 and
  that supports MJPEG capture, via `/sys/class/video4linux/*/device/..`), and
  `class AuraPro` (context manager: open node, start stream in a background thread feeding
  the ring, stop on exit) with:
  - `status() -> dict` (ready, state, sizes, model);
  - `scan(timeout=15) -> Scan(page: bytes, laser: bytes)`: capture, wait for sizes, find both
    stills, ack only when both were found; raise `ScanIncomplete` (and do NOT ack) otherwise;
  - `pending() -> Scan | None`: if state != 0 and sizes are non-zero, collect that pair and
    ack (used for pedal scans and to drain a queue);
  - `set_exposure(v)`.
- `cli.py` + `__main__.py`, entry point `czuraura`:
  - `czuraura status`
  - `czuraura scan [--out DIR] [--exposure N]` -> `DIR/page_0001.jpg`, `DIR/laser_0001.jpg`
    (numbering continues after the highest existing number in DIR, never overwrites)
  - `czuraura pedal [--out DIR] [--exposure N]`: first collect any queued scans (they are
    saved, never discarded; print how many), then wait for pedal presses and save each pair
    until Ctrl-C.
  - Clear one-line errors: scanner not found ("switch it to scanner mode: long-press the knob,
    then short-press"), busy (another program has the camera), incomplete scan (not
    acknowledged, the scanner will re-send it).
- `errors.py`: `DeviceNotFound`, `DeviceBusy`, `ScanIncomplete`.

## Tests (`tests/`, plain `python -m unittest`, no hardware)

- `find_still`: clean frame, still merged after preview data, still split from its end
  (returns None), two stills in one buffer, wrong size.
- payload encoding: capture/ack/exposure bytes exactly as in protocol.md; exposure clamping
  and little-endian order (2000 -> `d0 07`).
- `sizes()` parsing of the 8-byte reply.
- CLI numbering: next free number in a directory.
- A fake ExtensionUnit + fake frame source to test `scan()` acks only after both stills and
  raises `ScanIncomplete` without acking when one is missing; `pending()` drain order.

## Hardware checks (done by the maintainer, not in CI)

1. `czuraura status` from idle.
2. `czuraura scan` x3, files decode, state back to 00.
3. `czuraura pedal`, three presses -> three pairs; one press while the tool is not running,
   then start it -> the queued pair is saved.
4. `czuraura scan --exposure 0` and `4000` -> visibly brighter / darker.
