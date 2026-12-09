"""
Small utility functions, 'constants', and such, used by multiple files.

:author: dstokes
"""

import calendar
from datetime import datetime
import sys
import time
from typing import Tuple

import wx

try:
    from ctypes import windll
    # noinspection PyUnresolvedReferences
    DOUBLE_CLICK_DEBOUNCE_TIME = windll.user32.GetDoubleClickTime()
except (ImportError, AttributeError):
    DOUBLE_CLICK_DEBOUNCE_TIME = 300


from endaq.device import Recorder, DeviceStatusCode, DeviceError
from endaq.device.command_interfaces import FileCommandInterface, SerialCommandInterface


# ===============================================================================
#
# ===============================================================================

def isCompiled() -> bool:
    """ Is this a compiled (i.e. with PyInstaller) application?
    """
    return getattr(sys, 'frozen', False)


#===============================================================================
# Time utility functions, etc.
#===============================================================================

def datetime2int(val: datetime | wx.DateTime,
                 tzOffset: int = 0):
    """ Convert a date/time object (either a standard Python datetime.datetime
        or wx.DateTime) into the UTC epoch time (i.e. UNIX time stamp).
    """
    if isinstance(val, wx.DateTime):
        return val.GetTicks() + tzOffset
    return int(calendar.timegm(val.utctimetuple()) + tzOffset)


def time2int(val: str, tzOffset: int = 0) -> int:
    """ Parse a time string (as returned from `TimeCtrl.GetValue()`) into
        seconds since midnight.
    """
    t = datetime.strptime(str(val), '%H:%M:%S')
    return int((t.hour * 60 * 60) + (t.minute * 60) + t.second + tzOffset)


def makeWxDateTime(val: datetime | wx.DateTime | int | float) -> wx.DateTime:
    """ Create a `wx.DateTime` instance from a standard `datetime`, time tuple
        (or a similar 'normal' tuple), epoch timestamp, or another
        `wx.DateTime` object.
    """
    if isinstance(val, datetime):
        val = datetime2int(val)
    if isinstance(val, (int, float)):
        val = time.gmtime(val)
    elif isinstance(val, wx.DateTime):
        # XXX: Not sure this is correct for wxPython4
        # return wx.DateTimeFromDateTime(val)
        return val
    # Assume a struct_time or other sequence:
    return wx.DateTime.FromDMY(val[2], val[1]-1, val[0], val[3], val[4], val[5])


def getUtcOffset(seconds=False) -> int | float:
    """ Get the local offset from UTC time, in hours or seconds (float).

        :param seconds: If `True`, return the offset in whole seconds. If
            `False`, return the offset in fractional hours.
    """
    gt = time.gmtime()
    lt = time.localtime()
    val = (time.mktime(lt) - time.mktime(gt))
    if lt.tm_isdst == 1:
        val += 3600

    if not seconds:
        val /= 60.0 * 60.0

    return val


#===============================================================================
#
#===============================================================================

def deviceString(device: Recorder):
    """ Little utility function to generate a nice string for a recorder.
    """
    # TODO: Move this to `Recorder.__str__()`?
    if device.name:
        return f'{device.productName} "{device.name}" ({device.serial})'
    else:
        return f"{device.productName} ({device.serial})"


#===============================================================================
#
#===============================================================================

def getClipboardText() -> str:
    """ Retrieve text from the clipboard.
    """
    if not wx.TheClipboard.IsOpened():
        wx.TheClipboard.Open()

    obj = wx.TextDataObject()
    if wx.TheClipboard.GetData(obj):
        return obj.GetText()

    return ""


#===============================================================================
# Device status checks
#===============================================================================

def isOnline(device: Recorder) -> bool:
    """ Is the device in an 'online' state? Note that local USB devices are
        inherently online. Note that sleeping is considered online; use
        `isSleeping()` for that.
    """
    if device.isVirtual:
        return False
    elif not device.isRemote:
        return True
    if not device.hasCommandInterface:
        # Very old firmware and/or no serial command interface.
        return True

    # TODO: Also exclude timed out devices?
    status = device.command.status[1]
    if status is None:
        # File command interface never sets status
        return isinstance(device.command, FileCommandInterface)

    if status is not None and 400 <= status < 500:
        # Codes 400-499 are 'offline' variants of positive codes 0-99
        return False
    return status not in (DeviceStatusCode.ERR_DISCONNECTED,
                          DeviceStatusCode.OFFLINE,
                          DeviceStatusCode.SHUTDOWN,
                          DeviceStatusCode.RESET_PENDING,
                          DeviceStatusCode.START_PENDING,
                          DeviceStatusCode.STOP_PENDING,
                          DeviceStatusCode.UPLOADING,
                          DeviceStatusCode.WAKING,
                          )


def isSleeping(device: Recorder) -> bool:
    """ Is the device in a 'sleeping' state?
    """
    if not device.hasCommandInterface:
        return False
    status = device.command.status[1]
    if status is not None and 300 <= status < 400:
        # Codes 300-399 are 'periodic' variants of positive codes 0-99
        return True

    # For display purposes, WAKING is considered SLEEPING
    return status in (DeviceStatusCode.SLEEPING,
                      DeviceStatusCode.WAKING)


def isGateway(device: Recorder) -> bool:
    """ Is the device a HDS Gateway box?
    """
    # Gateway-ness is currently determined by bits in the device's `RecorderTypeUID`.
    devtype = device.getInfo('RecorderTypeUID', 0)
    return bool(devtype & 0x20000000)  # bit and 29 (gateway)


def isLocked(device: Recorder) -> Tuple[bool, bool]:
    """ Has the hardware been 'claimed' for exclusive use via `setLockID()`?
        This version uses only cached values and does not issue a command.
    """
    if not device.hasCommandInterface or device.apiVersion < 3:
        return False, False

    lock = device.command.lockId[1]
    if not lock or not any(lock):
        return False, False
    return True, device.command.hostId == lock


def isRecording(device: Recorder) -> bool:
    """ Is the device in a 'recording' state?
    """
    if not device.hasCommandInterface or not device.command.canRecord:
        return False

    status = device.command.status[1]
    return (status in (DeviceStatusCode.RECORDING,
                       DeviceStatusCode.RECORDING_PERIODIC,
                       DeviceStatusCode.TRIGGERING,
                       DeviceStatusCode.TRIGGERING_PERIODIC,
                       DeviceStatusCode.STREAMING))


def isWifi(device: Recorder) -> bool:
    """ Is the device connected via Wi-Fi?
    """
    if not device.hasWifi:
        return False

    # Simplistic test, will likely need revision later.
    return 'mqtt' in str(device.command).lower()


def canLock(device: Recorder) -> bool:
    return device.hasCommandInterface and device.command.canLock


def setWaking(device: Recorder,
              status: DeviceStatusCode = DeviceStatusCode.WAKING):
    """ If a device is in a 'sleeping' state, force its reported status to
        a 'waking' or 'pending' one.
    """
    if isSleeping(device):
        ts, _status, msg = device.command.status
        device.command.status = ts, status, msg


#===============================================================================
# Math functions copied from enDAQ Lab.
# FUTURE: Move shared code to a common subrepo?
#===============================================================================

def mapRange(x, in_min, in_max, out_min, out_max, clamp=False):
    """ Given a value `x` between `in_min` and `in_max`, get the equivalent
        value relative to `out_min` and `out_max`.
    """
    val = ((x - in_min) * (out_max - out_min) /
            (in_max - in_min) + out_min)
    if clamp:
        if val > out_max:
            return out_max
        elif val < out_min:
            return out_min
    return val
