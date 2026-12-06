# CZUR Aura Pro USB protocol (as observed)

Reverse-engineered from USB captures of the vendor's Windows application and verified
on Linux against one unit (Aura Pro, firmware id `ET14_20190705A_SPI`, model string `ET14R`).
Values marked *unknown* were seen but not explained.

## Device

- USB `04fc:1101`, product string `CZUR`, manufacturer `iCatchtek Co Ltd`, USB 2.0,
  UVC 1.00 camera (Sunplus/iCatchtek SoC). Interfaces: 0 VideoControl, 1 and 2 VideoStreaming,
  3 and 4 UAC audio (microphone).
- The scanner appears on USB **only in scanner mode**: long-press the knob (> 1 s) to switch
  on (lamp mode), then short-press it once (the scanner indicator lights).
- Linux binds `uvcvideo`. The MJPEG streaming interface (2) is the first video node of the
  device (e.g. `/dev/video4`); the second node is metadata.
- Lamp brightness (knob) and the optional side lights (touch button at the back) are handled
  inside the scanner. **They produce no USB traffic and cannot be controlled from the host.**
- A small display on top of the arm (visible when the arm is folded down) shows `X/Y`:
  scans pending transfer / transferred.

## Streams

- Preview: MJPEG on interface 2, format 2, frame 1 = **1536x1152**, 30 fps. This is what the
  vendor app uses. Other MJPEG sizes up to 4608x3456 are advertised; 16 MP does not stream.
- **Scans arrive as still frames inside the MJPEG stream**: two JPEGs with an APP1 (EXIF)
  header (`FF D8 FF E1`), the page and the laser image, about 40 ms apart, UVC payload header
  still bit (0x20) set:
  - page: **4320x3240** JPEG, about 0.7 to 2.2 MB;
  - laser: **1536x1152** JPEG with three red laser lines across the page (for curvature).
- A still may arrive **merged with preview frames** in one buffer (no clean frame boundary).
  Search the buffer for `FF D8 FF E1` at an offset `o` where `o + size - 2` holds `FF D9`,
  with `size` from selector 0x0b (below).
- Standard UVC still capture (method 2, trigger on interface 2) also works and gives a
  4608x3456 JPEG, but **without** the laser image. The vendor app does not use it.

## Vendor extension unit

Unit id **3** on interface 0 (the unit id differs between models, the GUID does not: an ET26 Pro, `04fc:6333`, lists the same GUID as unit **1**, not verified on hardware; the driver looks the unit up by GUID), GUID `{63610682-5070-49ab-b8cc-b3855e8d221d}`, 32 selectors.
Reached with ordinary UVC class requests (SET_CUR 0x01, GET_CUR 0x81, GET_LEN 0x85); on Linux
through `UVCIOC_CTRL_QUERY` on the video node, no driver detach needed.

Write payloads start with `0x7a`, then an operation byte (seen: `0x10`, `0x20`, `0x30`,
`0x90`, `0xff`), then a sub-command byte, then arguments. GET replies start with the selector
number and echo the operation byte.

| Sel | Direction | Payload | Meaning |
|---|---|---|---|
| 0x0a | SET | `7a 10 a9 00` | **Capture** (page + laser). Stills arrive about 2 to 2.6 s later. |
| 0x0a | GET (4) | `NN 00 00 00` | **State**: `00` idle; `02` a scan is pending (pedal or capture); `04`/`06` seen while several scans were queued (bit meaning not settled). |
| 0x0b | GET (8) | two u32 LE | **Sizes** of the pending page and laser JPEG; zero while none. |
| 0x0d | SET | `7a 20 a9 00 a7` | **Acknowledge** the pending pair. State returns to `00` (or the next queued scan). |
| 0x0f | SET | `7a 30 b9 <u16 LE>` | **Exposure**, 0..4000 (the vendor slider; 2000 = middle). Higher = darker; affects page and laser image. Takes about 3 s to settle: a capture right after the change still shows mostly the old brightness. |
| 0x1b | GET (1) | `01` | Ready (read by the vendor app at start). |
| 0x1d | SET then GET (30) | `7a 10` + zeros | Read firmware id string. |
| 0x1f | GET (5) | ASCII | Model string (`ET14R`). |
| 0x0e | SET then GET (21) | `7a ff 00 10 a7` + zeros | Read serial number (ASCII). |
| 0x18 | SET/GET 4096-byte blocks | `00 10 …` then `00 20 …` | Read a 41 508-byte blob, probably laser calibration. |
| 0x19 | SET | `7a 30 c3 <year u16 BE> mon day hour min sec` | Set the scanner clock. |
| 0x12 | SET | `7a 90 00 00 a7` | Sent by the app at start and when options change. *Unknown*. |
| 0x0f | SET | `7a 10 64 02 3c` | Sent once at app start. *Unknown*. |
| 0x1e, 0x14, 0x0d | SET | `7a 20 b8 a7`, `7a 10 9e 01 a7`, `7a 30 a9 00 a7` | Sent at app start. *Unknown*; **not needed** for scanning. |

## Scan flows

**Host-triggered scan** (verified without any start-up sequence):
1. Start the MJPEG stream at 1536x1152.
2. SET 0x0a `7a 10 a9 00`.
3. Poll GET 0x0b until non-zero: sizes `(page, laser)`.
4. Find both stills in the stream (see "Streams").
5. SET 0x0d `7a 20 a9 00 a7`. State returns to `00`.

**Pedal** (the pedal plugs into the scanner's USB-A port and is not a USB device of its own):
- A press makes the scanner capture by itself; the host sends nothing.
- State 0x0a becomes `02`, 0x0b holds the sizes, and the pair is sent in the stream. Until the
  host acknowledges, the scanner **re-sends the pair about every 8 s**.
- With no host reading, the scanner **queues** scans (display `0/12` -> `1/12`). Queued scans
  may be real pages: a driver must not discard them at start. Observed only after a host had
  opened the stream in the same session; a press with the camera closed (no program running)
  left the state at `00` with nothing queued in one test.
- **Acknowledge only after both stills were found.** An acknowledged scan is gone.

**Auto scan, colour modes, facing pages, cropping**: done by the vendor application on the
host. No device command.

## Not explained

- The exact bit meaning of state values `04`/`06`.
- Selector 0x12 and the start-up writes in the last table row.
- The calibration blob format and how the laser lines map to page curvature.
