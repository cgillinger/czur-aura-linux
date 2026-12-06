# czuraura

A small Linux userspace driver for the CZUR Aura Pro book scanner. It captures the raw
page photo (4320x3240 JPEG) and the laser-line image (1536x1152 JPEG) with named commands,
without the vendor software, a VM or replayed USB captures.

Pure Python 3.10+, standard library only. It uses the kernel `uvcvideo` driver: V4L2 for the
stream and `UVCIOC_CTRL_QUERY` for the scanner's vendor extension unit. No libusb, no udev
rule (the video node gets an ACL for the seated user). 64-bit Linux (x86_64, aarch64).

The protocol is documented in [docs/protocol.md](docs/protocol.md), the design in
[docs/driver-design.md](docs/driver-design.md).

## Put the scanner in scanner mode first

The scanner shows up on USB only in scanner mode: long-press the knob (more than 1 s) to
switch it on (lamp mode), then short-press it once. The scanner indicator lights.

## Install

    pip install --user .

or run from a checkout without installing:

    python3 -m czuraura status

## Commands

    czuraura status
    czuraura scan  [--out DIR] [--exposure N]
    czuraura pedal [--out DIR] [--exposure N]

- `status`: model, ready flag, pending-scan state and sizes.
- `scan`: capture one pair, saved as `DIR/page_0001.jpg` and `DIR/laser_0001.jpg`. Numbering
  continues after the highest number already in `DIR`; existing files are never overwritten.
  Scans already queued in the scanner are saved first.
- `pedal`: saves any scans queued in the scanner (it never discards them), then waits for
  pedal presses and saves each pair until Ctrl-C.
- `--exposure N`: 0..4000 (higher is darker; 2000 is the vendor's middle).

A scan is acknowledged to the scanner only after both images were found (and written to
disk). If one is missing the command fails with a message and the scanner sends the pair
again.

## What it does not do

- The lamp brightness and the side lights are handled inside the scanner and cannot be
  controlled over USB.
- No cropping, flattening (de-curving from the laser lines) or colour processing yet; the
  output is the raw page photo plus the laser image.
- No start-up sequence, clock setting or calibration read: only the commands listed in the
  protocol document are sent.

## Tests

    python3 -m unittest discover -s tests

The tests need no hardware.

## Licence

Code: GPL-2.0-or-later OR MIT, your choice (see `LICENSE` and `LICENSE-MIT`).
Documentation in `docs/`: CC BY 4.0 (see `docs/LICENSE`).
