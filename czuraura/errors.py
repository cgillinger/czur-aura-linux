# SPDX-License-Identifier: GPL-2.0-or-later OR MIT
"""Exceptions raised by czuraura."""


class CzurError(Exception):
    """Base class for all czuraura errors."""


class DeviceNotFound(CzurError):
    """No CZUR Aura Pro (USB 04fc:1101) with an MJPEG capture node was found."""

    def __init__(self, message=None):
        super().__init__(
            message
            or "scanner not found: switch it to scanner mode "
            "(long-press the knob, then short-press it once)"
        )


class DeviceBusy(CzurError):
    """The camera is in use by another program."""

    def __init__(self, message=None):
        super().__init__(
            message or "the camera is busy: another program is using the scanner"
        )


class ScanIncomplete(CzurError):
    """A scan pair was announced but not both stills were found.

    The scan has NOT been acknowledged, so the scanner will send it again.
    """

    def __init__(self, message=None):
        super().__init__(
            (message or "stills missing")
            + " (scan incomplete: not acknowledged, the scanner will re-send it)"
        )


class StreamError(CzurError):
    """The video stream could not be set up as requested."""


class StreamLost(StreamError):
    """The preview stream died or stopped delivering frames.

    `reason` is one of "error" (the capture thread failed), "ended" (the frame
    source stopped by itself) or "silent" (no frame for too long).
    """

    def __init__(self, message=None, reason="error"):
        super().__init__(message or "the video stream was lost")
        self.reason = reason


class DeviceGone(StreamLost):
    """The scanner disappeared from the bus (unplugged, or switched off)."""

    def __init__(self, message=None):
        super().__init__(message or "the scanner disappeared (unplugged or switched off)",
                         reason="device_gone")


class SelectorNotDeclared(CzurError):
    """The extension unit does not declare this selector in its bmControls.

    uvcvideo answers ENOENT for such selectors, so nothing is sent.
    """

    def __init__(self, selector=None):
        super().__init__(f"skipped: selector 0x{selector:02x} not declared"
                         if selector is not None else "skipped: selector not declared")
        self.selector = selector
