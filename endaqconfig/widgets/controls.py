"""
Device control buttons and column population/content formatting.
"""
import logging
from time import time
from typing import Union

import wx
from wx.lib.agw import ultimatelistctrl as ULC

from endaq.device.response_codes import DeviceStatusCode
from endaq.device import CommandError, UnsupportedFeature, Recorder, Gateway

from . import battery_icons
from . import icons
from .events import EvtConfig, EvtRecord, EvtStream, EvtLockDevice, EvtBlink, EvtReset, EvtShutdown
from ..common import deviceString, isOnline, isGateway, isLocked, canLock, isSleeping, mapRange

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    # noinspection PyUnusedImports
    from .device_dialog import DeviceSelectionDialog


logger = logging.getLogger(__name__)


# ===========================================================================
#
# ===========================================================================

# Status display: (list column text, list text color, tooltip text).
# `None` for color uses default. `None` for tooltip uses list column text.
# Note that some codes are for display and may not be in `DeviceStatusCode`
# (e.g. 29 and 101). If status >= 200, use status % 100.
STATUS_DISPLAY = {
    -110: ("Disconnected",  wx.RED,                     None),
    -10:  ("Error",         wx.RED,                     None),  # Also default for other errors
    0:    ("Ready",         None,                       None),
    1:    ("Ready",         None,                       None),
    10:   ("Recording",     wx.BLUE,                    "Recording/Streaming"),
    20:   ("Resetting",     wx.Colour(0, 200, 0),       None),
    29:   ("Updating",      wx.Colour(0, 200, 0),       "Updating Software"),
    30:   ("Starting",      wx.Colour(0, 200, 0),       "Starting Recording"),
    31:   ("Stopping",      wx.BLUE,                    "Stopping Recording"),
    40:   ("Triggering",    wx.Colour(0, 200, 0),       "Awaiting Trigger"),
    50:   ("Uploading",     wx.BLUE,                    "Uploading to Cloud"),
    60:   ("Streaming",     wx.BLUE,                    "Streaming Data"),
    100:  ("Sleeping",      wx.Colour(100, 100, 100),   None),
    101:  ("Waking",        wx.Colour(100, 100, 200),   None),
    110:  ("Offline",       wx.Colour(200, 200, 200),   None),
    111:  ("Shutdown",      wx.Colour(200, 0, 0),       "System shutting down"),
}


def getStatusDisplay(status: Union[DeviceStatusCode, int]) -> tuple[str, wx.Colour, str]:
    """ Get the 'status' list column contents/color and tooltip text. Unknown
        and special status codes are handled appropriately.
        
        :param status: Device status, as `DeviceStatusCode` or integer.
        :returns: Tuple of (column text, column text color, tooltip text).
            Color `None` means use efault.
    """
    if status in STATUS_DISPLAY:
        text, color, tooltip = STATUS_DISPLAY[status]
        return text, color, tooltip or text

    origStatus = status
    suffix = tipSuffix = ''

    if status >= 200:
        if status < 400:
            tipSuffix = ' (checking Wi-Fi periodically)'
        else:
            tipSuffix = ' (offline)'
        suffix = '*'
        status = status % 100

    if status not in STATUS_DISPLAY:
        status = -10 if status < 0 else (status // 10) % 10

    text, color, tooltip = STATUS_DISPLAY.get(status, (None, None, None))
    if text is None:
        text, tooltip = '', f'\u00ABDeviceStatusCode {origStatus}\u00BB'
    else:
        text, tooltip = f'{text}{suffix}', f'{tooltip or text}{tipSuffix}'

    return text, color, tooltip


# ===========================================================================
#
# ===========================================================================

class ListControlButtons(wx.Panel):
    """
    Panel containing device control buttons (start/stop recording and config).
    Its icons are also used in device dialog context menus and reboot/shutdown
    button widgets.
    """

    BG_NORMAL = None  # Taken from widget's defaults
    FG_NORMAL = None

    ICONS: list = None  # class variable, a list of icons, set on first use


    def __init__(self, root, parent, device, index, column,
                 showConfig=True):
        """
        Panel containing device control buttons (start/stop recording and
        config).

        :param root: The dialog root.
        :param parent: The parent widget (the list control).
        :param device: The corresponding recorder for this row.
        :param index: The index of the row in the list.
        :param column: The list control column index.
        :param showConfig: If `True`, show the configuration button.
        """
        super().__init__(parent, -1)
        self.root = root
        self.list = parent
        self.device = device
        self.index = index
        self.column = column

        self.recording = False
        self.uploading = False

        bg = parent.GetBackgroundColour()
        self.SetBackgroundColour(bg)

        sizer = wx.BoxSizer(wx.HORIZONTAL)
        self.SetSizer(sizer)

        self.addButtons(sizer, showConfig)
        self.updateButtons()

        sizer.Fit(self)


    # noinspection unreachable-code
    @classmethod
    def _loadImages(cls):
        """ Load the images used on the buttons (also used by the context
            menu). Images are cached as a class attribute.
        """
        # noinspection non-overlapping-comparison
        if cls.ICONS is None:
            img = icons.control_buttons.GetImage()

            numIcons = 10
            size = img.GetWidth() // numIcons
            cls.ICONS = []
            for col in range(numIcons):
                cls.ICONS.append([img.GetSubImage(wx.Rect(col * size, row * size, size, size)).ConvertToBitmap()
                                  for row in range(4)])


    def addButtons(self, sizer: wx.Sizer, showConfig: bool):
        """ Add the buttons to the panel.

            :param sizer: The containing sizer.
            :param showConfig: If `True`, show the configuration button.
        """
        self._loadImages()
        (self.configIcons, self.recordIcons, self.stopIcons, self.streamIcons,
         self.specialIcons, self.lockIcons, self.lockedIcons, self.blinkIcons,
         self.rebootIcons, self.shutdownIcons) = self.ICONS

        # Order of normal icons: Idle, mouse over, clicked, disabled
        # 'special' icons: actively recording (disabled), actively streaming (disabled),
        #  Locked by another, locked by another (disabled)

        size = self.configIcons[0].GetSize()
        style = wx.NO_BORDER | wx.BU_EXACTFIT

        def _add(icons, tooltip, handler,
                 sizerprops=wx.EXPAND | wx.RESERVE_SPACE_EVEN_IF_HIDDEN):
            """ Helper to do the button-adding busy work. """
            btn = wx.BitmapButton(self, -1, icons[0], style=style, size=size)
            btn.SetBitmapCurrent(icons[1])
            btn.SetBitmapPressed(icons[2])
            btn.SetBitmapDisabled(icons[3])
            btn.SetBackgroundColour(self.GetBackgroundColour())
            btn.SetToolTip(tooltip)
            sizer.Add(btn, 1, sizerprops)
            btn.Bind(wx.EVT_BUTTON, handler)
            return btn

        self.stopBtn = _add(self.stopIcons, 'Stop Recording/Streaming', self.OnStopButton)
        self.recBtn = _add(self.recordIcons, 'Start Recording', self.OnRecordButton)
        self.streamBtn = _add(self.streamIcons, 'Start Streaming', self.OnStreamButton)
        self.configBtn = _add(self.configIcons, 'Configure Device', self.OnConfigButton, wx.EXPAND)
        self.lockBtn = _add(self.lockIcons, 'Set Device Lock', self.OnLockButton)

        self.stopBtn.Enable(False)
        self.streamBtn.Enable(self.device.command.canStream)
        self.lockBtn.Enable(canLock(self.device))
        self.configBtn.Show(showConfig)

        if self.BG_NORMAL is None:
            self.__class__.BG_NORMAL = self.recBtn.GetBackgroundColour()
            self.__class__.FG_NORMAL = self.recBtn.GetForegroundColour()


    def updateLock(self):
        """ Update the lock button icon and tooltip based on current LockID.
        """
        if not canLock(self.device):
            self.lockBtn.Enable(False)
            self.lockBtn.UnsetToolTip()
            return

        locked, mine = isLocked(self.device)

        icons = self.lockedIcons if locked else self.lockIcons
        self.lockBtn.SetBitmap(icons[0])
        if not locked or mine:
            self.lockBtn.SetBitmapCurrent(icons[1])
            self.lockBtn.SetBitmapPressed(icons[2])
            self.lockBtn.SetBitmapDisabled(icons[3])
        elif locked:
            lockedOther = self.specialIcons[2]
            lockedOtherDisabled = self.specialIcons[3]
            self.lockBtn.SetBitmapCurrent(lockedOther)
            self.lockBtn.SetBitmapPressed(lockedOther)
            self.lockBtn.SetBitmapDisabled(lockedOtherDisabled)
        else:
            self.lockBtn.SetBitmapCurrent(icons[3])
            self.lockBtn.SetBitmapPressed(icons[3])
            self.lockBtn.SetBitmapDisabled(icons[3])

        if mine:
            self.lockBtn.SetToolTip('You have control of this device\nClick to release lock')
        elif locked:
            self.lockBtn.SetToolTip('This device has been locked by another user')
        else:
            self.lockBtn.SetToolTip('Device unlocked (available)\nClick to set lock')


    def updateButtons(self, enabled=True):
        """ Update the button labels, tooltips, and enabled/disabled state.

            :param enabled: If `True`, buttons will be allowed to become
                enabled according to device state. If `False`, buttons
                will all be forced to be disabled.
        """

        try:
            status = self.device.command.status[1]
            if status and status >= 200:
                status %= 100
        except (AttributeError, CommandError, UnsupportedFeature):
            status = None

        self.recording = status in (DeviceStatusCode.START_PENDING,
                                    DeviceStatusCode.RECORDING,
                                    DeviceStatusCode.RECORDING_PERIODIC,
                                    DeviceStatusCode.TRIGGERING,
                                    DeviceStatusCode.TRIGGERING_PERIODIC)
        self.streaming = status in (DeviceStatusCode.STREAMING,)
        self.uploading = status == DeviceStatusCode.UPLOADING

        recOrStream = self.streaming or self.recording

        enabled = enabled and status not in (DeviceStatusCode.STOP_PENDING,
                                             DeviceStatusCode.START_PENDING,
                                             DeviceStatusCode.RESET_PENDING,
                                             DeviceStatusCode.WAKING,
                                             DeviceStatusCode.OFFLINE,
                                             DeviceStatusCode.SHUTDOWN,
                                             DeviceStatusCode.UPLOADING)

        # Note: Even if the parent panel is disabled, the buttons are
        # individually disabled as well. This is deliberately done to
        # ensure they render correctly.
        self.Enable(enabled)
        self.recBtn.Enable(enabled
                           and self.device.command.canRecord
                           and not recOrStream)

        self.streamBtn.Enable(enabled
                              and self.device.command.canStream
                              and not recOrStream)

        if self.configBtn.IsShown():
            self.configBtn.Enable(enabled
                                  and self.device.hasConfigInterface
                                  # and self.device.config.available
                                  and not recOrStream)

        self.stopBtn.Enable(enabled and recOrStream)

        # Set 'active' disabled variant icons
        self.recBtn.SetBitmapDisabled(self.specialIcons[0] if self.recording
                                      else self.recordIcons[3])
        self.streamBtn.SetBitmapDisabled(self.specialIcons[1] if self.streaming
                                      else self.streamIcons[3])

        self.updateLock()


    def _postEvent(self, event):
        """ Helper to post events generated by list item control buttons.
        """
        self.list.Select(self.index)
        if self.root and not self.root.IsBeingDeleted():
            wx.PostEvent(self.root, event)


    # =======================================================================
    #
    # =======================================================================

    def OnRecordButton(self, _evt):
        """ Handle Start Recording button press.
        """
        self._postEvent(EvtRecord(device=self.device, stop=False))


    def OnStopButton(self, _evt):
        """ Handle Stop Recording button press.
        """
        self._postEvent(EvtRecord(device=self.device, stop=True))


    def OnConfigButton(self, _evt):
        """ Handle Configure button press.
        """
        self._postEvent(EvtConfig(device=self.device))


    def OnStreamButton(self, _evt):
        """ Handle Stream button press.
        """
        self._postEvent(EvtStream(device=self.device))


    def OnLockButton(self, _evt):
        """ Handle Lock button press.
        """
        locked, mine = isLocked(self.device)
        self._postEvent(EvtLockDevice(device=self.device,
                                      clear=locked,
                                      force=wx.GetKeyState(wx.WXK_CONTROL)))


# ===========================================================================
#
# ===========================================================================

class ListContextMenu(wx.Menu):
    """ 'Right Click' menu for device list items. Duplicates most of the
        functionality of the item control buttons.
    """

    def _addMI(self, label, handler, bitmap=None, helpString='', kind=wx.ITEM_NORMAL):
        """ Helper to simplify adding list items. """
        mi = self.Append(wx.ID_ANY, label, helpString, kind)
        if bitmap:
            mi.SetBitmap(bitmap)
        self.Bind(wx.EVT_MENU, handler, id=mi.GetId())
        return mi


    def __init__(self, root, device, devlist, index):
        """ 'Right Click' menu for device list items.
        """
        self.root = root
        self.list = devlist
        self.device = device
        self.index = index
        super().__init__()

        ListControlButtons._loadImages()
        icons = ListControlButtons.ICONS


        locked, mine = isLocked(self.device)
        anothers = locked and not mine

        status = self.device.command.status[1]
        isRecording = status in (DeviceStatusCode.RECORDING,
                                 DeviceStatusCode.RECORDING_PERIODIC,
                                 DeviceStatusCode.TRIGGERING,
                                 DeviceStatusCode.TRIGGERING_PERIODIC,
                                 DeviceStatusCode.STREAMING)
        available = isOnline(device) and status != DeviceStatusCode.WAKING
        devstr = deviceString(self.device)

        # TODO: Only show commands device supports? Makes it more consistent
        #  (visible means the device is capable, disabled means not right now)
        config = self._addMI(f"Configure {devstr}...", self.OnConfig, icons[0][0])
        startRec = self._addMI(f"Start Recording", self.OnStartRecording, icons[1][0])
        startStream = self._addMI(f"Start Streaming", self.OnStartStreaming, icons[4][0])
        stopRec = self._addMI("Stop Recording/Streaming", self.OnStopRecording, icons[2][0])
        self.AppendSeparator()
        lock = self._addMI(f"Lock {devstr}", self.OnLock, icons[6][0])
        self.AppendSeparator()
        blink = self._addMI("Blink Recorder LEDs", self.OnBlink, icons[7][0])

        self.AppendSeparator()
        reboot = self._addMI(f"Reset/Reboot {devstr}...", self.OnDeviceReset, icons[8][0])

        if isGateway(self.device):
            shutdown = self._addMI("Power Off", self.OnDeviceShutdown, icons[9][0])
            shutdown.Enable(available and not anothers)

        # TODO: Handle very old devices without command interfaces?
        config.Enable(available and not anothers)
        startRec.Enable(available and self.device.command.canRecord and not anothers and not isRecording)
        startStream.Enable(available and self.device.command.canStream and not anothers and not isRecording)
        stopRec.Enable(available and not anothers and isRecording)
        blink.Enable(available and self.device.apiVersion >= 3)
        reboot.Enable(available and not anothers)

        self.clearLock = locked
        self.forceLock = anothers and wx.GetKeyState(wx.WXK_CONTROL)
        lock.Enable(self.device.command.canLock and available and not locked or mine or self.forceLock)

        if locked:
            lock.SetBitmap(icons[5][0])

        if mine:
            lock.SetItemLabel(f'Unlock {devstr}')
        elif self.forceLock:
            lock.SetItemLabel(f"Force clear lock on {devstr}")


    def _postEvent(self, event):
        self.list.Select(self.index)
        if self.root and not self.root.IsBeingDeleted():
            wx.PostEvent(self.root, event)


    def OnStartRecording(self, _evt):
        """ Handle Start Recording menu item.
        """
        self._postEvent(EvtRecord(device=self.device, stop=False))


    def OnStartStreaming(self, _evt):
        """ Handle Start Recording menu item.
        """
        self._postEvent(EvtStream(device=self.device))


    def OnStopRecording(self, _evt):
        """ Handle Stop Recording menu item.
        """
        self._postEvent(EvtRecord(device=self.device, stop=True))


    def OnConfig(self, _evt):
        """ Handle Configure menu item.
        """
        self._postEvent(EvtConfig(device=self.device))


    def OnLock(self, _evt):
        """ Handle Lock menu item.
        """
        self._postEvent(EvtLockDevice(device=self.device,
                                      clear=self.clearLock,
                                      force=self.forceLock))


    def OnBlink(self, _evt):
        """ Handle Blink menu item.
        """
        self._postEvent(EvtBlink(device=self.device))


    def OnDeviceReset(self, _evt):
        """ Handle Reset menu item.
        """
        self._postEvent(EvtReset(device=self.device))


    def OnDeviceShutdown(self, _evt):
        """ Handle the Power Off menu item.
        """
        self._postEvent(EvtShutdown(device=self.device))


# ===========================================================================
# Column 'formatters.' They actually set the column display and return the
# value for the list sorting (usually the same as the display text, if any).
# Standard arguments are the `Recorder`, the index (row), the column number,
# and the root window/dialog.
# ===========================================================================

def _attribFormatter(attrib: str,
                     default: str,
                     dev: Recorder,
                     index: int,
                     column: int,
                     root: "DeviceSelectionDialog") -> str:
    """ Adds a column populated with a Recorder's attribute. Meant to be used
        with `partial()` to supply the first 2 arguments.

        :param attrib: The device's attribute name.
        :param default: The default value to display if the attribute is `None`.
        :param dev: The device beind displayed.
        :param index: The list index (row).
        :param column: The index of the column being populated.
        :param root: The parent window/dialog.
        :return: A string for use in column sorting (same as what's shown).
    """
    val = str(getattr(dev, attrib, default) or '')
    root.list.SetStringItem(index, column, f" {val} ", [])

    return val


def populateButtonColumn(dev: Recorder,
                         index: int,
                         column: int,
                         root: "DeviceSelectionDialog") -> str:
    """ Add a column containing buttons.

        :param dev: The device beind displayed.
        :param index: The list index (row).
        :param column: The index of the column being populated.
        :param root: The parent window/dialog.
        :return: A string for use in column sorting ("" in this case).
    """
    pan = ListControlButtons(root, root.list, dev, index, column)
    root.list.SetItemWindow(index, column, pan, expand=True)
    root.minWidths[root.buttonCol] = pan.GetSize()[0]
    return ""


def populateBatteryColumn(dev: Recorder,
                          index: int,
                          column: int,
                          root: "DeviceSelectionDialog") -> str:
    """ Add/update a column containing the battery status icon.

        :param dev: The device beind displayed.
        :param index: The list index (row).
        :param column: The index of the column being populated.
        :param root: The parent window/dialog.
        :return: A string for use in column sorting.
    """
    # noinspection non-overlapping-comparison
    if column is None or not isOnline(dev):
        return ''

    batIcon, batDesc = 0, 'Battery state not reported'

    try:
        batStat = dev.command._battery[1]
        batName, batDesc = battery_icons.batStat2name(batStat)
        batIcon = root.batteryIconIndices.get(batName, 0)
    except KeyError:
        # Probably old, doesn't support getBatteryState()
        pass

    root.list.SetStringItem(index, column, '', batIcon)
    return batDesc


def populateStatusColumn(dev: Recorder,
                         index: int,
                         column: int,
                         root: "DeviceSelectionDialog") -> str:
    """ Add/update a column displaying the device status.

        :param dev: The device being displayed.
        :param index: The list index (row).
        :param column: The index of the column being populated.
        :param root: The parent window/dialog.
        :return: A string for use in column sorting.
    """
    # noinspection unreachable-code
    # noinspection non-overlapping-comparison
    if column is None:
        return ''

    try:
        _, code, msg = dev.command.status
        code = code or DeviceStatusCode.IDLE
    except (AttributeError, UnsupportedFeature):
        code, msg = DeviceStatusCode.IDLE, ''

    if (dev.hasCommandInterface
            and not dev.command.available
            and 'MQTT' not in str(dev.command)
            and not isinstance(dev, Gateway)):
        # Non-MQTT devices only report state when queried, and do not
        # report as many states. Base status on the last command sent.
        t, cmd = dev.command.lastCommand
        cmd = (cmd or {}).get('EBMLCommand', {})
        if cmd and t < time() + 45:
            if 'RecStart' in cmd:
                code, msg = DeviceStatusCode.START_PENDING, ''
            elif 'RecStop' in cmd:
                code, msg = DeviceStatusCode.STOP_PENDING, ''
            elif 'Reset' in cmd:
                # XXX: this causes problems with the gateway
                code, msg = DeviceStatusCode.RESET_PENDING, ''
            elif 'FlashPackage' in cmd or 'SecureUpdateAll' in cmd:
                # An update command. No DeviceStatusCode for 'upload pending'
                # but there is one in STATUS_TEXT. Replace if one gets
                # added to the DeviceStatusCode enum.
                code, msg = 29, ''
            elif any(k.startswith('Legacy') for k in cmd):
                # Legacy update command. See above.
                code, msg = 29, ''

    if code == DeviceStatusCode.STREAMING:
        # Only show a device as 'streaming' if the stream is getting saved.
        if not dev.command.streaming():
            code = DeviceStatusCode.RECORDING

    text, color, _tooltip = getStatusDisplay(code)
    if not color:
        color = root.list.GetTextColour()

    if isSleeping(dev):
        t = time() - dev.command.status[0]
        idx = int(mapRange(t, 0, 130, root.ICON_WAKING_FIRST, root.ICON_WAKING_LAST, clamp=True))
        root.list.SetStringItem(index, column, text, idx)
        item = root.list.GetItem(index, column)
        # logger.debug(f'{dev.serial} sleep progress: {t:.2f}s index {idx} (from {(root.ICON_WAKING_FIRST, root.ICON_WAKING_LAST)})')
    else:
        # root.list.SetStringItem(index, column, text)
        item = root.list.GetItem(index, column)
        item.SetText(text)
        item.SetImage([])
        root.list.SetItem(item)

    font = root.list.GetFont()
    item.SetMask(ULC.ULC_MASK_FONTCOLOUR | ULC.ULC_MASK_FONT)
    item.SetTextColour(color)
    item.SetFont(font)
    root.list.SetItem(item)

    return code
