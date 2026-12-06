# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""The scanner models the driver knows, by USB product id (vendor 04fc)."""

import dataclasses

USB_VENDOR = "04fc"


@dataclasses.dataclass(frozen=True)
class Model:
    product_id: str
    name: str
    verified: bool            # False = never run against real hardware by the author
    preview: tuple            # MJPEG preview size (width, height)
    still: tuple | None       # still size; None = the largest MJPEG frame the device lists
    fallback_unit: int | None  # extension unit id if the descriptor lookup fails; None = no guess
    family: str = "xu"        # "xu": vendor commands (Aura Pro); "stream-still": plain UVC stream
                              # where a pedal press inserts a large still (see streamstill.py)

    @property
    def label(self):
        return self.name if self.verified else f"{self.name} (experimental, unverified)"


MODELS = {
    "1101": Model("1101", "CZUR Aura Pro", True, (1536, 1152), (4320, 3240), 3),
    "6333": Model("6333", "CZUR laser family (ET16-ET28), e.g. ET26 Pro", False,
                  (1536, 1152), None, None, "stream-still"),
}

DEFAULT_PRODUCT = "1101"


def model_for(product_id):
    """The Model for a product id such as "1101", or None."""
    return MODELS.get((product_id or "").strip().lower())


def stream_still_products():
    """USB product ids of the models driven by streamstill.StreamStillScanner."""
    return [pid for pid, m in MODELS.items() if m.family == "stream-still"]


def still_size(model, mjpeg_frames):
    """The still resolution to expect: the model's own, else the largest listed MJPEG frame."""
    if model.still is not None:
        return model.still
    frames = list(mjpeg_frames)
    return max(frames, key=lambda wh: wh[0] * wh[1]) if frames else None
