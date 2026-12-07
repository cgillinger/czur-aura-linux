# czuraura

A small Linux userspace driver for the CZUR Aura Pro book scanner. It captures the raw
page photo (4320x3240 JPEG) and the laser-line image (1536x1152 JPEG) with named commands,
without the vendor software, a VM or replayed USB captures.

Pure Python 3.10+, standard library only. It uses the kernel `uvcvideo` driver: V4L2 for the
stream and `UVCIOC_CTRL_QUERY` for the scanner's vendor extension unit. No libusb, no udev
rule (the video node gets an ACL for the seated user). 64-bit Linux (x86_64, aarch64).

The protocol is documented in [docs/protocol.md](docs/protocol.md), the design in
[docs/driver-design.md](docs/driver-design.md).

Models (`czuraura/models.py`): `04fc:1101` Aura Pro (verified, "xu" family: vendor commands over the
extension unit). `04fc:6333` CZUR laser family ET16-ET28, e.g. ET26 Pro ("stream-still" family,
**experimental**: tried on one ET26 Pro only, through its owner's test runs; see below).

## ET26 Pro (04fc:6333): experimental, no vendor commands

Measured on one ET26 Pro with the kernel `uvcvideo` driver: no vendor (XU) command works through
the kernel there, so **none is ever sent** to this model (`AuraPro` refuses it). What does work:

- A plain UVC MJPEG stream at 1536x1152 (about 15 fps) runs all the time.
- Each press of the pedal inserts **one** frame of 7936x5952 (about 2 MB) into that stream.
  `StreamStillScanner` finds it by the frame size in the JPEG header (SOF), after checking the
  JPEG start and end markers; a cut-off or corrupt frame is never returned as a picture (a cut-off
  large frame is reported as `bad_still`, so a lost press is not silent).
- A software capture (`take_still()`) stops the preview, opens the largest MJPEG size, drops two
  frames and returns the third, then restarts the preview. A pedal press during that time is lost.

Not available: the laser picture, flattening (curvature data), exposure control, any
acknowledgement from the scanner. Pedal presses less than about 4 s apart were all seen in the
test; closer ones are untested.

```python
from czuraura import StreamStillScanner, list_stream_scanners

node = list_stream_scanners()[0].path
with StreamStillScanner(node) as sc:          # preview runs in a background thread
    ev = sc.take_still()                      # StreamEvent(kind="still", data=<JPEG>, width, height, timestamp)
    # or wait for the pedal: sc.peek_still(), then sc.drop_still() once saved
    # sc.latest_preview() is the newest preview StreamEvent; sc.check() raises StreamLost / DeviceGone
```

`StreamStillScanner(node).events()` is the same without a thread: a blocking iterator of
`StreamEvent`s (`kind` is `preview`, `still` or `bad_still`; each has `data`, `width`, `height`, a
monotonic `timestamp` and a `sequence`); `preview()` yields only the preview JPEGs.

## Put the scanner in scanner mode first

The scanner shows up on USB only in scanner mode: long-press the knob (more than 1 s) to
switch it on (lamp mode), then short-press it once. The scanner indicator lights.

## Install

    pip install --user .

or run from a checkout without installing:

    python3 -m czuraura status

## Commands

    czuraura status
    czuraura devices
    czuraura probe [--capture DIR] [--log-dir DIR]
    czuraura scan  [--out DIR] [--exposure N]
    czuraura pedal [--out DIR] [--exposure N]

- `devices`: list the scanners found (node and USB bus path). It does not stream or take the camera, but opens each candidate node briefly to ask for its capabilities.
- `probe`: test kit for other models, see the Swedish section below. Reads the model, node, extension-unit id (found by GUID in the USB descriptors, fallback 3 for the Aura Pro only), state register and MJPEG sizes; `--capture DIR` takes one picture and writes a JSON log.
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

## ET26 Pro och testkit (svenska)

**ET26 Pro (USB `04fc:6333`) är experimentell.** Den är bara provad på en enda ET26 Pro. Där fungerar
inga av tillverkarens USB-kommandon via Linux-kärnan, så drivrutinen skickar inga alls till den
modellen. Fotografering sker i stället ur videoströmmen: en trampa-tryckning lägger en enda
stor bild (7936x5952) i strömmen, och `StreamStillScanner` plockar ut den. Skärmknappen tar en
bild genom att stänga av förhandsvisningen en kort stund. Lasern, utplattning av sidkrökningen
och exponeringsreglage finns inte. Tryck på trampan medan en skärmbild tas går förlorat.

## Testkit för andra modeller (svenska)

Drivrutinen kan också prata med CZUR ET26 Pro ("ET Max", USB `04fc:6333`) och andra i
laserfamiljen ET16-ET28. **Det är experimentellt**: provat på en enda ET26 Pro genom ägarens
testkörningar, inga andra modeller i familjen (bara Aura Pro är verifierad). Kommandot `probe` visar om det fungerar, utan att ändra något på skannern:

    czuraura probe                         # visar bara läget, fotograferar inte
    czuraura probe --capture ~/czur-test   # tar EN bild och sparar den + en loggfil i mappen

Utan installation (om du fått filen `czuraura.pyz`): `python3 czuraura.pyz probe --capture ~/czur-test`.

Programmet skriver ut modell, videonod, extension unit-nummer (hittas via GUID, inte antaget),
tillståndsregistret och de bildstorlekar skannern anger. Med `--capture` sparas `probe_page.jpg`
(och `probe_laser.jpg` om skannern skickar en) samt en loggfil `czuraura-probe-*.json` med alla steg,
tider och råa registervärden. Skicka loggfilen (och gärna bilden) tillbaka för analys.

På ET26 Pro saknar enhetens extension unit vissa kommandon (sizes 0x0b, kvittens 0x0d, ready 0x1b). `probe`
skickar aldrig ett kommando som enheten inte deklarerar i sin descriptor (bmControls) och skriver ut
vilka som är deklarerade. Med `--capture` körs då tre experiment, vart och ett för sig: A (vanlig
UVC-stillbild i största storleken, `probe_full.jpg`), B (leverantörens fotograferingskommando på
preview-strömmen, sparar bilder som avviker från 1536x1152 som `probe_still_N.jpg`) och C (läser
pedalregistret 0x11 före och efter, skriver aldrig). `--experiments` tvingar det även på Aura Pro
(avråds: A i full storlek strömmar inte på Aura, och B lämnar en okvitterad skanning kvar i skannern).

Säkerhet: bara de dokumenterade kommandona skickas (ta bild och kvittera). Inget skrivs till
skannerns minne, kalibrering eller firmware. Serienummer skrivs aldrig ut och döljs i loggen.

## Using it from Python (v0.2)

    from czuraura import AuraPro, list_devices

    for d in list_devices():            # every matching node, lowest number first
        print(d.path, d.usb_path)       # "/dev/video4", "1-3.2": tells equal units apart

    with AuraPro(list_devices()[0].path) as dev:
        frame = dev.latest_preview_frame()   # Preview(data, timestamp, sequence) or None
        dev.check_stream()                   # raises StreamLost / DeviceGone if the stream died
        scan = dev.scan(before_ack=save)     # as before

- **Preview tap.** `latest_preview()` returns the newest complete live-view JPEG (bytes), or
  `None`; `latest_preview_frame()` adds a monotonic timestamp and a sequence number so a
  consumer can skip frames it already has. The tap only keeps references to the last four
  buffers and finds the frame (by walking the JPEG markers) when asked, so nothing is copied
  or parsed per frame. It never returns a still (a JPEG with an EXIF segment), and the ring
  that `scan()` and `pending()` use is untouched.
- **`list_devices()`** returns every matching node as a `DeviceEntry(path, usb_path, ...)`, or
  an empty list (it does not raise). `find_device()` still returns the first path.
- **Stream health.** `last_frame_at` is the time of the last buffer. `health()` returns a
  `StreamHealth` snapshot and never raises; `check_stream()` raises `StreamLost`
  (`reason`: `error`, `ended`, `silent`) or `DeviceGone` (the video node vanished or the read
  failed with ENODEV and similar) when the stream is dead, so an unplug is seen within about
  five seconds (`AuraPro.SILENCE_LIMIT_S`, or `check_stream(max_silence=...)`) without waiting
  for the next scan. Both are cheap enough to call every half second.

Everything from v0.1 works unchanged.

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
