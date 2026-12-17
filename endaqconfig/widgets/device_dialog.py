"""
Dialog for selecting and/or controlling recording devices.

TODO: Broker selection cosmetics
TODO: Automatic connect to a default broker (if provided on init and 'use remote' starts checked)
TODO: Automatically connect to the first broker found (if no default and 'use remote' starts checked)
"""

from collections import namedtuple
import datetime
from functools import partial
import logging
import os.path
import threading
from time import time
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from weakref import WeakKeyDictionary

import wx
import wx.lib.sized_controls as sc
import wx.lib.mixins.listctrl as listmix
from wx.lib.agw import ultimatelistctrl as ULC
import wx.lib.filebrowsebutton as FBB

from endaq.device import (Recorder, RECORDERS, RECORDERS_BY_SN, UnsupportedFeature,
                          CommandError, DeviceError, deviceChanged,
                          DeviceStatusCode, _module_busy)
from endaq.device.base import os_specific
from endaq.device.command_interfaces import CommandInterface
from endaq.device.mqtt.discovery import MDNSFinder, MDNSInfo
from endaq.device.mqtt.mqtt_interface import MQTTCommandInterface, MQTTConnector

from endaqconfig.common import isLocked, isOnline, isSleeping, isRecording, setWaking
from endaqconfig.config_dialog import ConfigDialog, openConfigDialog
from endaqconfig.widgets import battery_icons
from endaqconfig.widgets import icons
from endaqconfig.widgets.broker_dialog import BrokerDialog
from endaqconfig.widgets.controls import (
    _attribFormatter, populateStatusColumn, populateButtonColumn,
    populateBatteryColumn, ListControlButtons, ListContextMenu,
    STATUS_DISPLAY)
from endaqconfig.widgets.events import (
    EVT_RECORD, EVT_STREAM, EVT_CONFIG, EVT_LOCK_DEVICE, EVT_BLINK,
    EVT_BROKER_SELECTED, EVT_MQTT_CONNECTING, EVT_MQTT_CONNECTED,
    EVT_MQTT_DISCONNECTED, EVT_MQTT_ERROR, EVT_RESET, EVT_SHUTDOWN,
    EvtMQTTError, EVT_THREAD_COMPLETE, EVT_THREADS_COMPLETE)
from endaqconfig.widgets.threads import (DeviceScanThread, DeviceCommandThread,
                                         BrokerConnectThread, ThreadWatcher,
                                         makeThreadErrorMessage)
from endaqconfig.widgets.shared import DeviceToolTip, promptDeviceReboot, promptDeviceShutdown, ask
import endaq.device.command_interfaces

logger = logging.getLogger(__name__)

import endaq.device
endaq.device.logger.setLevel(logging.DEBUG)

# ===========================================================================
# Threshold values for showing warning or error icons
# ===========================================================================

# Thresholds for showing device low free space messages, severe and moderate
SPACE_MIN_MB = 16
SPACE_WARN_MB = SPACE_MIN_MB * 4

# Thresholds for showing moderate warnings when device and calibration are
# approaching their expiration dates. If 0 or fewer days remain, a severe
# warning is displayed.
CAL_WARN_DAYS = datetime.timedelta(days=120)
DEV_WARN_DAYS = datetime.timedelta(days=182)

DEFAULT_BROKER = ""

DISCONNECT_TIMEOUT_MS = 10_000
CONNECT_FAIL_TIMEOUT_MS = 30_000


# ===========================================================================
#
# ===========================================================================

class DeviceSelectionDialog(sc.SizedFrame, listmix.ColumnSorterMixin):
    """ The (non-modal) window for selecting a device to configure.
        Despite the name, it is a `wx.Frame`.
    """

    ID_SET_TIME = wx.NewIdRef()
    ID_START_RECORDING = wx.NewIdRef()

    # Indices of icons in the `PyImageList`. Proportional to severity.
    # Icons after these are battery level, etc.
    ICON_NONE, ICON_INFO, ICON_WARN, ICON_ERROR = range(4)

    # Named tuple to make handling columns slightly cleaner (names vs. indices).
    ColumnInfo = namedtuple("ColumnInfo", ['name',       # Column header text
                                           'formatter',  # To-string function
                                           ])

    # The displayed columns. Each key/value is turned into `ColumnInfo`.
    # TODO: Assemble lists of columns piecemeal based on arguments
    COLUMNS = {
        "Path": partial(_attribFormatter, "path", ""),
        "Name": partial(_attribFormatter, "name", ""),
        "Type": partial(_attribFormatter, "productName", ""),
        "Serial #": partial(_attribFormatter, "serial", ""),
        "Status": populateStatusColumn,
        "Bat.": populateBatteryColumn,
        "Device Control": populateButtonColumn
    }

    ADVANCED_COLUMNS = {
        "Path": partial(_attribFormatter, "path", ""),
        "Name": partial(_attribFormatter, "name", ""),
        "Type": partial(_attribFormatter, "productName", ""),
        "Serial #": partial(_attribFormatter, "serial", ""),
        "Status": populateStatusColumn,
        "HW Rev.": partial(_attribFormatter, "hardwareVersion", ''),
        "FW Rev.": partial(_attribFormatter, "firmware", ''),
        "Bat.": populateBatteryColumn,
        "Device Control": populateButtonColumn,
    }

    # Tool tips for the 'record' button
    RECORD_UNSELECTED = "No recorder selected"
    RECORD_UNSUPPORTED = "Device does not support recording via software"
    RECORD_ENABLED = "Initiate recording on all capable devices"

    SERIAL_TIMEOUT = 5
    MQTT_TIMEOUT = 125


    # ==============================================================================
    #
    # ==============================================================================

    def GetListCtrl(self):
        # Required by ColumnSorterMixin
        # Is this still required in wxPython >= 4?
        return self.list


    def __init__(self, *args, **kwargs):
        """ Constructor. Takes standard frame arguments, plus:

            :keyword filter: An optional function to exclude devices from
                the list. It should take a `Recorder` as an argument, and
                return a boolean.
            :keyword autoUpdate: A number of milliseconds to delay between
                checks for changes to attached recorders. 0 will never
                automatically refresh. Default is 500 ms.
            :keyword scanInterval: The number of milliseconds between
                scans for new devices. Default is 4000 ms.
            :keyword showWarnings: If `False`, battery age and calibration
                expiration warnings will not be shown for selected devices.
                Default is `True`.
            :keyword showConnection: If `True`, the connection type icon
                (USB, Wi-Fi, Bluetooth) will be shown on the left side of
                each devices' row.
            :keyword showAdvanced: If `True`, show additional columns of
                information (hardware/firmware version, etc.). Default is
                `False`.
            :keyword hideClock: If `True`, the "Set all clocks" button will
                be hidden. Default is `False`.
            :keyword icon: A `wx.Icon` for the dialog (for platforms that
                support title bar icons). `None` (default) will use the
                package default. `False` will show no icon.
            :keyword tooltips: If `True` (default), show list tooltips
                containing all important device infomation.
            :keyword checks: If `True` (default), show checkboxes for each device.
            :keyword https: If `True` (default), show HTTPS devices (e.g., Gateways).
            :keyword remote: If `True` (default), show the MQTT broker selection field.
            :keyword remoteChecked: The initial state of the 'use remote'
                checkbox, if `remote` is `True`.
            :keyword broker: The name of the default, initially selected
                broker. `None` will select the first found.
            :keyword connector: An existing `endaq.device.mqtt.MQTTConnector`
                instance, if one was already created.
            :keyword showSave: If `True`, show the save path selector.
            :keyword savePath: The default save path for streams.
            :keyword prefs: A dict-like object of retained settings.
                Items with keys that duplicate the keyword arguments listed
                above will be used as defaults.
        """
        # Clear cached devices
        RECORDERS.clear()

        self.prefs = kwargs.pop('prefs', {})  # Note: only modify this in place
        # logger.debug(f'{self.prefs=}{dict(self.prefs)}')
        _kwargs = dict(self.prefs)
        _kwargs.update(kwargs)

        self.autoUpdate: Union[int, bool] = _kwargs.get('autoUpdate', 250)
        self.scanInterval: Union[int, bool] = _kwargs.get('scanInterval', 4000)
        self.hideClock: bool = _kwargs.get('hideClock', False)
        self.showWarnings: bool = _kwargs.get('showWarnings', True)
        self.showConnection: bool = _kwargs.get('showConnection', True)
        self.showAdvanced: bool = _kwargs.get('showAdvanced', False)
        self.filter: Callable = _kwargs.get('filter', lambda x: True)
        self.checks: bool = _kwargs.get('checks', True)
        self.https: bool = _kwargs.get('https', True)
        self.remote: bool = _kwargs.get('remote', True)
        self.remoteChecked: bool = _kwargs.get('remoteChecked', self.remote)
        self.showSave: bool = _kwargs.get('showSave', True)
        self.savePath: str = _kwargs.get('savePath', '')
        self.connector: MQTTConnector = _kwargs.get('connector', None)

        self._initialConnector = self.connector  # Not disconnected on close
        if self.connector:
            # If using an existing connector, store existing callbacks for later restoration
            self._initialCallbacks = (self.connector.updateCallback,
                                      self.connector.connectCallback,
                                      self.connector.disconnectCallback)
        else:
            self._initialCallbacks = None, None, None

        self.defaultBroker: str = _kwargs.get('broker', DEFAULT_BROKER)
        icon = _kwargs.get('icon', None)
        tooltips = _kwargs.get('tooltips', True)

        # Not currently used, but consistent with the main dialog.
        self.DEBUG = _kwargs.get('debug', False)

        # Filter out any non-SizedFrame keyword arguments
        frameKwargs = {k: v for k, v in kwargs.items()
                       if k in ('id', 'title', 'pos', 'style', 'name')}
        frameKwargs.setdefault('title', 'Device Control')
        sc.SizedFrame.__init__(self, *args, **frameKwargs)
        self._shutDown = False

        # `SizedFrame` (unlike `SizedDialog`) has no border around its
        # contents. Add one, and match the background so it doesn't show.
        self.GetSizer().GetItem(self.mainPanel).SetFlag(wx.EXPAND | wx.ALL)
        self.GetSizer().GetItem(self.mainPanel).SetBorder(sc.GetDialogBorder(self))
        self.SetBackgroundColour(self.mainPanel.GetBackgroundColour())

        icon = icon or icons.icon.GetIcon()
        self.SetIcon(icon)

        self.updateTimer = wx.Timer(self)
        self.updateCount: int = 0
        self.updateCancelled = threading.Event()  # Use as callback for getBatteryStatus/ping commands
        self.scanThread: DeviceScanThread = None

        self.disconnectTimer = wx.Timer(self)  # Timer to remove MQTT devices after disconnection
        self.connectFailTimer = wx.Timer(self)  # Failsafe to re-enable broker selection if connect thread fails

        self.updatingDisplay = threading.Event()  # Set while updating, so other calls skip.
        self.menuOpen = threading.Event()  # Set while context menu open, preventing list updates.

        self.recorders: List[Recorder] = []  # The currently-displayed recorders.
        self.foundRecorders: List[Recorder] = []  # The last set of discovered recorders
        self.recorderStatus: Dict[Recorder, Tuple] = {}  # Recorder status, battery state, and path, keyed by `Recorder`
        self.recorderTimeouts: Dict[Recorder, float] = {}  # Time to remove a recorder from `recorderStatus` if not in `getDevices()`
        self.recordersByIndex: Dict[int, Recorder] = {}  # `Recorder` instances keyed by list index.
        self.indicesByRecorder: Dict[Recorder, int] = {}  # List index keyed by `Recorder`
        self.checkedRecorders: set[Recorder] = set()  # Checked items/recorders (to keep checks after list updates)

        self.threads: Dict[Recorder, DeviceCommandThread] = WeakKeyDictionary()
        self.windows: Dict[Recorder, ConfigDialog] = WeakKeyDictionary()  # Open config windows
        self.specialStates: Dict[Recorder, str] = WeakKeyDictionary()  # Special display state text

        if self.https or self.remote:
            self.finder = MDNSFinder(keepalive=1200)
            self.finder.start()
        else:
            self.finder = None
        self.brokerInfo: Optional[MDNSInfo] = None  # Selected MQTT broker's mDNS info

        # TODO: Better column collection (assemble piecemeal based on parameters)
        cols = self.ADVANCED_COLUMNS if self.showAdvanced else self.COLUMNS
        self.columns = [self.ColumnInfo(name, formatter)
                        for name, formatter in cols.items()]

        pane = self.GetContentsPane()
        pane.SetSizerProps(expand=True)

        self.initList(pane, tooltips)

        if self.checks:
            self._addSelectButtons(pane, self.savePath)

        # Selected device info
        self.infoText = wx.StaticText(pane, -1, " \n \n \n")
        self.infoText.SetSizerProps(expand=True)
        self.infoText.Show(self.showWarnings)

        self.textColorNormal = self.infoText.GetForegroundColour()
        self.textColorError = wx.RED

        if self.remote is not None:
            self._addBrokerSelect(pane)

        self._addButtons(pane)

        self.populateList()
        self.Fit()
        self.SetMinSize((640, 300))
        self.SetMaxSize((1500, 600))
        self.SetSize((640, 440 if self.checks else 300))

        self.Layout()
        self.Centre()

        self.Bind(wx.EVT_SHOW, self.OnShow)
        self.Bind(wx.EVT_CLOSE, self.OnClose)
        self.Bind(wx.EVT_WINDOW_DESTROY, self.OnDestroy)
        self.Bind(EVT_RECORD, self.OnStartRecording)
        self.Bind(EVT_STREAM, self.OnStartStreaming)
        self.Bind(EVT_CONFIG, self.OnConfigButton)
        self.Bind(EVT_BLINK, self.OnBlink)
        self.Bind(EVT_LOCK_DEVICE, self.OnLockDevice)
        self.Bind(EVT_RESET, self.OnRebootDevice)
        self.Bind(EVT_SHUTDOWN, self.OnShutdownDevice)
        self.Bind(EVT_THREAD_COMPLETE, self.OnThreadComplete)
        self.Bind(EVT_THREADS_COMPLETE, self.OnThreadsComplete)

        self.Bind(wx.EVT_TIMER, self.OnUpdateTimerTick, id=self.updateTimer.GetId())
        self.Bind(wx.EVT_TIMER, self.OnConnectFailTimer, id=self.connectFailTimer.GetId())
        self.Bind(wx.EVT_TIMER, self.OnDisconnectTimer, id=self.disconnectTimer.GetId())


    # TODO: REMOVE NEXT COMMENT LATER (linter doesn't like monkeypatched sizer methods, clutters everything up)
    # noinspection PyUnresolvedReferences
    def _addBrokerSelect(self, pane):
        """ Add MQTT Broker selection widgets.
        """
        selpane = self.brokerPane = sc.SizedPanel(pane, -1)
        selpane.SetSizerType("horizontal")
        selpane.SetSizerProps(expand=True)
        self.remoteCheck = wx.CheckBox(selpane, -1, "Show Remote Devices")
        self.remoteCheck.SetSizerProps(valign='centre')

        self.brokerLabel = wx.StaticText(selpane, -1, "Broker:")
        self.brokerLabel.SetSizerProps(valign='centre', border=(['top', 'left'], 2))
        self.brokerNameField = wx.TextCtrl(selpane, style=wx.TE_READONLY)
        self.brokerNameField.SetSizerProps(expand=True, proportion=1)
        self.brokerSelectBtn = wx.Button(selpane, -1, "Select...")
        self.brokerSelectBtn.SetSizerProps(valign='centre', border=(['right'], 16))
        self.brokerMessageText = wx.StaticText(selpane, -1, ' '*40, style=wx.ST_ELLIPSIZE_END)
        self.brokerMessageText.SetSizerProps(proportion=2, valign='centre',
                                             border=(['top'], 2))

        self.remoteCheck.Bind(wx.EVT_CHECKBOX, self.OnRemoteCheckChanged)
        self.brokerSelectBtn.Bind(wx.EVT_BUTTON, self.OnBrokerSelect)
        self.Bind(EVT_BROKER_SELECTED, self.OnBrokerSelected)
        self.Bind(EVT_MQTT_CONNECTING, self.OnMQTTConnecting)
        self.Bind(EVT_MQTT_CONNECTED, self.OnMQTTConnected)
        self.Bind(EVT_MQTT_DISCONNECTED, self.OnMQTTDisconnected)
        self.Bind(EVT_MQTT_ERROR, self.OnMQTTError)


    def showBrokerSelection(self, show=True):
        """ Show or hide the broker name/button/etc.
        """
        self.brokerLabel.Enable(show)
        self.brokerNameField.Enable(show)
        self.brokerSelectBtn.Enable(show)
        self.brokerMessageText.Enable(show)
        # self.brokerLabel.Show(show)
        # self.brokerNameField.Show(show)
        # self.brokerSelectBtn.Show(show)
        # self.brokerMessageText.Show(show)


    # TODO: REMOVE NEXT LINE LATER (linter doesn't like monkeypatched sizer methods, clutters everything up)
    # noinspection PyUnresolvedReferences
    def _addSelectButtons(self, pane, defaultPath=''):
        """ Add buttons for selecting and controlling selected items.
        """
        try:
            if not (defaultPath and os.path.isdir(defaultPath)):
                defaultPath = ''
        except (TypeError, ValueError):
            defaultPath = ''

        ListControlButtons._loadImages()
        startIcons = ListControlButtons.ICONS[1]
        stopIcons = ListControlButtons.ICONS[2]
        streamIcons = ListControlButtons.ICONS[3]

        buttonpane = sc.SizedPanel(pane, -1)
        buttonpane.SetSizerType("grid", {'rows': 2, 'cols': 3, 'growable_col': (2, 1)})
        buttonpane.SetSizerProps(expand=True)

        def _add(label, icons, tooltip, handler):
            """ Helper to do the button-adding busy work. """
            btn = wx.Button(buttonpane, -1, label)
            btn.SetBitmap(icons[0], wx.LEFT)
            btn.SetBitmapCurrent(icons[1])
            btn.SetBitmapPressed(icons[2])
            btn.SetBitmapDisabled(icons[3])
            btn.SetBitmapMargins((0, 0))
            btn.SetToolTip(tooltip)
            btn.Enable(False)
            btn.Bind(wx.EVT_BUTTON, handler)
            return btn

        self.multiStartBtn = _add('Start Checked', startIcons,
                                  "Send the start recording command to all checked devices",
                                  self.OnStartSelected)
        self.multiStreamBtn = _add('Stream from Checked', streamIcons,
                                   "Send the start command to all checked devices, "
                                   "saving output to the specified directory",
                                   self.OnStreamSelected)

        self.savePathField = FBB.DirBrowseButton(buttonpane,
                                                 labelText="Save to:",
                                                 initialValue=defaultPath,
                                                 changeCallback=self.OnSavePathPicked)
        self.savePathField.SetSizerProps(valign='center', expand=True, proportion=1)

        self.multiStopBtn = _add('Stop Checked', stopIcons,
                                   "Send the stop command to all checked devices",
                                   self.OnStopSelected)

        self.syncCheck = wx.CheckBox(buttonpane, -1, 'Sync on Stop')
        self.syncCheck.SetToolTip("When stopping multiple streaming devices, "
                                  "attempt to synchronize recording times.")
        self.syncCheck.SetSizerProps(valign='center', expand=True, proportion=1)
        self.syncCheck.SetValue(self.prefs.get('syncOnStop', False))


    # TODO: REMOVE NEXT LINE LATER (linter doesn't like monkeypatched sizer methods, clutters everything up)
    # noinspection PyUnresolvedReferences
    def _addButtons(self, pane):
        """ Add device selection dialog bottom buttons.
        """
        buttonpane = sc.SizedPanel(pane, -1)
        buttonpane.SetSizerType("horizontal")
        buttonpane.SetSizerProps(expand=True)

        self.setClockButton = wx.Button(buttonpane, self.ID_SET_TIME,
                                        "Set All Clocks")
        self.setClockButton.SetSizerProps(halign="left")
        self.setClockButton.SetToolTip("Set the time of every attached "
                                       "recorder with a real-time clock")
        self.Bind(wx.EVT_BUTTON, self.OnSetClocks, id=self.ID_SET_TIME)
        self.setClockButton.Show(not self.hideClock)

        self.recordButton = wx.Button(buttonpane, self.ID_START_RECORDING,
                                      "Start All Recorders")
        self.recordButton.SetSizerProps(halign="left")
        self.recordButton.SetToolTip(self.RECORD_ENABLED)
        self.Bind(wx.EVT_BUTTON, self.OnStartAllRecorders, id=self.ID_START_RECORDING)
        self.recordButton.Enable(False)

        sc.SizedPanel(buttonpane, -1).SetSizerProps(proportion=1)  # Spacer


    def updatePrefs(self):
        """ Update the window preferences dict (checkboxes, histories, etc.).
        """
        if self.remote:
            if checked := self.remoteCheck.GetValue():
                self.prefs['remoteChecked'] = checked
                if broker := self.brokerNameField.GetValue():
                    self.prefs['broker'] = broker
        if self.showSave:
            if filename := self.savePathField.GetValue():
                self.prefs['savePath'] = filename
            self.prefs['syncOnStop'] = self.syncCheck.GetValue()


    # TODO: REMOVE NEXT LINE LATER (linter doesn't like monkeypatched sizer methods, clutters everything up)
    # noinspection PyUnresolvedReferences
    def initList(self,
                 parent: wx.Panel,
                 tooltips: bool):
        """ Build and set up the device list control.

            :param parent: The parent Panel.
            :param tooltips: Show tooltips if `True`.
        """
        self.listToolTips: list[str] = []
        self.batteryCol: int = None
        self.buttonCol: int = None
        self.statusCol: int = None

        for i, col in enumerate(self.columns):
            if col.formatter == populateBatteryColumn:
                self.batteryCol = i
            elif col.formatter == populateButtonColumn:
                self.buttonCol = i
            elif col.formatter == populateStatusColumn:
                self.statusCol = i

        self.selected = None
        self.selectedIdx = None
        self.firstDrawing = True
        self.listWidth = 0

        self.lastUpdate = time()

        self.itemDataMap = {}  # required by ColumnSorterMixin

        self.list = ULC.UltimateListCtrl(parent, -1,
                                         agwStyle=(wx.LC_REPORT
                                                   | wx.BORDER_NONE
                                                   | wx.LC_HRULES
                                                   | wx.LC_SINGLE_SEL
                                                   | ULC.ULC_NO_ITEM_DRAG
                                                   # | wx.LC_VRULES
                                                   | ULC.ULC_HOT_TRACKING
                                                   # | ULC.ULC_BORDER_SELECT
                                                   ))

        self.list.AssignImageList(self.loadIcons(), wx.IMAGE_LIST_SMALL)
        self.list.SetSizerProps(expand=True, proportion=1)
        self.defaultColor = self.list.GetForegroundColour()
        self.defaultFont = self.list.GetFont()
        self.sleepingListFont = self.defaultFont.Italic()
        self.boldListFont = self.defaultFont.Bold()

        self.Bind(wx.EVT_LIST_ITEM_SELECTED, self.OnItemSelected, self.list)
        self.Bind(wx.EVT_LIST_ITEM_DESELECTED, self.OnItemDeselected, self.list)
        self.Bind(wx.EVT_LIST_COL_CLICK, self.OnColClick, self.list)
        self.list.Bind(wx.EVT_RIGHT_DOWN, self.OnListRightClick)

        if self.checks:
            self.Bind(ULC.EVT_LIST_ITEM_CHECKED, self.OnItemChecked, self.list)
            self.Bind(ULC.EVT_LIST_COL_CHECKED, self.OnHeaderChecked, self.list)

        # For doing per-item tool tips in the list
        self.lastToolTipItem = -1
        self.list.Bind(wx.EVT_MOTION, self.OnListMouseMotion)
        self.list.Bind(wx.EVT_LEAVE_WINDOW, self.OnExitWindow)

        # Manual tool tip generation (ULC tooltips seem broken)
        self.tooltipFrame = DeviceToolTip(self) if tooltips else None

        listmix.ColumnSorterMixin.__init__(self, len(self.columns))


    def loadIcons(self) -> ULC.PyImageList:
        """ Load the list icons (warning indicators and battery level icons)

        :return: An `wx.ImageList` containing the icons.
        """
        images = ULC.PyImageList(16, 16, style=ULC.IL_VARIABLE_SIZE)
        empty = wx.Bitmap(16, 16)
        empty.SetMaskColour(wx.BLACK)
        images.Add(empty)

        # for i in (wx.ART_INFORMATION, wx.ART_WARNING, wx.ART_ERROR):
        #     images.Add(wx.ArtProvider.GetBitmap(i, wx.ART_CMN_DIALOG, (16, 16)))
        for img in icons.STATUS_ICONS:
            images.Add(img.GetBitmap())

        self.batteryIconIndices = {}
        batImages = [item for item in vars(battery_icons).items()
                     if item[0].startswith('battery')]

        for i, (name, icon) in enumerate(batImages, images.GetImageCount()):
            self.batteryIconIndices[name] = i
            images.Add(icon.GetBitmap())

        self.ICON_CONNECTION_MSD = images.GetImageCount()
        images.Add(icons.connection_msd.GetBitmap())
        self.ICON_CONNECTION_USB = images.GetImageCount()
        images.Add(icons.connection_usb.GetBitmap())
        self.ICON_CONNECTION_WIFI = images.GetImageCount()
        images.Add(icons.connection_wifi.GetBitmap())
        self.ICON_CONNECTION_ETHERNET = images.GetImageCount()
        images.Add(icons.connection_ethernet.GetBitmap())

        # For future use: additional command interface types
        self.ICON_CONNECTION_BT = images.GetImageCount()
        images.Add(icons.connection_bt.GetBitmap())
        self.ICON_CONNECTION_LORA = images.GetImageCount()
        images.Add(icons.connection_lora.GetBitmap())

        # For future use: icons not determined by command interface type alone
        self.ICON_CONNECTION_WIFI_ETHERNET = images.GetImageCount()
        images.Add(icons.connection_wifi_ethernet.GetBitmap())
        self.ICON_CONNECTION_AP_ETHERNET = images.GetImageCount()
        images.Add(icons.connection_ap_ethernet.GetBitmap())
        self.ICON_CONNECTION_AP = images.GetImageCount()
        images.Add(icons.connection_ap.GetBitmap())

        self._loadWakingIcons(images)
        return images


    def _loadWakingIcons(self, images):
        img = icons.waking.GetImage()
        size = img.GetHeight()  # icons assumed to be square
        numIcons = img.GetWidth() // size

        self.ICON_WAKING_FIRST = images.Add(
                img.GetSubImage(wx.Rect(0, 0, size, size)).ConvertToBitmap())
        for col in range(1, numIcons):
            self.ICON_WAKING_LAST = images.Add(
                    img.GetSubImage(wx.Rect(col * size, 0, size, size)).ConvertToBitmap())


    def getConnectionIcon(self, dev):
        """ Get the index of the appropriate connection type icon.
        """
        if dev.available:
            # Mounted as a drive
            return self.ICON_CONNECTION_MSD

        try:
            # This is a primitive mechanism based on the `ConfigInterface`
            # subclass name. Some are for future use.
            # FUTURE: Connection types/icons not determinable by the command
            #  interface type alone (see `loadIcons()`)
            configname = dev.command.__class__.__name__.lower()
            if 'serial' in configname:
                return self.ICON_CONNECTION_USB
            elif 'mqtt' in configname:
                return self.ICON_CONNECTION_WIFI
            elif any(n in configname for n in ('bluetooth', 'bt', 'ble')):
                # For future use
                return self.ICON_CONNECTION_BT
            elif 'lora' in configname:
                # For future use
                return self.ICON_CONNECTION_LORA
            elif 'http' in configname:
                # NOTE: This is not a very good test; the HTTPS Gateway
                #   connection may be over Wi-Fi. But it's good enough for now.
                # Future: Consider better test and use Wi-Fi when appropriate.
                return self.ICON_CONNECTION_ETHERNET
        except (AttributeError, NotImplementedError, UnsupportedFeature):
            pass

        return self.ICON_NONE


    def setItemIcon(self, index, dev):
        """ Set the warning icon, message and tool tips for recorders with
            problems.
        """
        # TODO: Refactor this!
        tips = []
        bat = ''

        if self.batteryCol is not None:
            bat = self.itemDataMap[index][self.batteryCol]
            if bat:
                bat += '\n'

        icon = self.ICON_NONE

        now = datetime.datetime.now(datetime.timezone.utc)

        if dev.birthday:
            # HACK: datetime values differed at least 3 times between Python
            #  versions 3.9 and 3.12+; make explicitly sure we're using UTC.
            age = now - dev.birthday.replace(tzinfo=datetime.timezone.utc)
            lifeleft: datetime.timedelta = dev.LIFESPAN - age
        else:
            lifeleft = None
            age: datetime.timedelta = None

        pathtext = dev.path
        if dev.path and os.path.exists(dev.path):
            freeSpace = os_specific.getFreeSpace(dev.path) / 1048576
            if freeSpace < SPACE_WARN_MB:
                tip = f"⚠ This device is nearly full ({freeSpace:.2f} MB available)."
                icon = self.ICON_INFO
                if freeSpace < SPACE_MIN_MB:
                    tip += " This may prevent configuration."
                    icon = self.ICON_ERROR
                tips.append(tip)
        elif dev.path != 'mqtt':
            # Note: the MQTT API is still in progress. "mqtt" as path may change.
            pathtext = ''

        self.list.SetItemText(index, pathtext or '')

        if lifeleft is not None and lifeleft < DEV_WARN_DAYS:
            icon = max(icon, self.ICON_INFO)
            if lifeleft.days > 0:
                tips.append(f"🛈 This devices is {age.days} days old; battery life may be limited.")
            else:
                tips.append(f"⚠ This devices is {age.days} days old; battery life may be significantly limited.")
                icon = max(icon, self.ICON_WARN)

        # Check for cached cal data, skip if not present. As it can be slow
        # on MQTT devices (endaq.device circa 2025-09), reading this is done
        # in a separate thread.
        if dev.canRecord and dev._calibration:
            calExp = dev.getCalExpiration()
            if calExp:
                calExp = calExp.replace(tzinfo=datetime.timezone.utc)
                if calExp < now:
                    tips.append(f"⚠ This device's calibration has expired on {calExp.date()}.")
                    icon = max(icon, self.ICON_WARN)
                elif now - calExp < CAL_WARN_DAYS:
                    tips.append(f"🛈 This device's calibration will expire on {calExp.date()}.")
                    icon = max(icon, self.ICON_INFO)

        if self.showConnection:
            self.list.SetItemImage(index, [icon, self.getConnectionIcon(dev)])
        else:
            self.list.SetItemImage(index, [icon])

        tips.insert(0, bat)
        # Popup tool tips show battery status and each message on its own
        # line. In-dialog help message under list shows battery on one,
        # all other messages on the other.
        self.listMsgs[index] = ' '.join(tips)
        self.listToolTips[index] = '\n'.join(tips)


    def createColumns(self):
        """ Add the column headers to the list. Call at the very start
            (before starting the updating thread, so there's an initial
            display) and at the beginning of `populateList()`.
        """
        # NOTE: 1st column width way too narrow for Linux/macOS device paths!
        #  Maybe just let it truncate in display by default; it usually isn't
        #  critical info, and the user can resize the columns.
        self.minWidths = []

        start = 0
        cols = self.columns

        for i, c in enumerate(cols, start):
            self.list.InsertColumn(i, c[0])
            if i == 0 and self.checks:
                # Header checkbox, for checking/unchecking all rows
                header = self.list.GetColumn(i)
                header.SetKind(1)
                header.Check(False)
                self.list.SetColumn(i, header)

            if c.name == 'Path' and self.checks:
                # Room for the header checkbox and the column name
                width = self.list.GetTextExtent(c.name)[0] + 24
            elif c.name == 'Name':
                width = self.list.GetTextExtent('W' * 20)[0]
            elif c.formatter == populateStatusColumn:
                width = self.list.GetTextExtent('Awaiting Trigger')[0]
            elif i == self.batteryCol:
                width = 40
            elif c.name == 'Type':
                width = self.list.GetTextExtent('W8-R5000D40')[0] + 16
            else:
                width = self.list.GetTextExtent(c.name)[0]

            self.minWidths.append(width + 4)


    def populateList(self):
        """ Find recorders and add them to the list.
        """
        try:
            logger.debug('populating list')
            self.SetCursor(wx.Cursor(wx.CURSOR_WAIT))

            self.list.ClearAll()
            self.recordersByIndex.clear()
            self.indicesByRecorder.clear()
            self.itemDataMap.clear()
            self.listWidth = 0

            self.createColumns()

            # This is to provide tool tips for individual list rows
            self.listMsgs = [None] * len(self.recorders)
            self.listToolTips = [None] * len(self.recorders)

            for idx, dev in enumerate(self.recorders):
                path = dev.path or ''
                index = self.list.InsertImageStringItem(idx, path, [0], int(self.checks))
                self.list.EnableItem(index, enable=isOnline(dev))
                # print(f'{dev} {dev.command.status} {isOnline(dev)=} {isSleeping(dev)=}')

                self.itemDataMap[index] = [dev.path]
                self.recordersByIndex[index] = dev
                self.indicesByRecorder[dev] = index

                for i, col in enumerate(self.columns[1:], 1):
                    try:
                        val = col.formatter(dev, index, i, self)  # populates item and returns data map value
                    except (IOError, DeviceError) as err:
                        logger.error(f'Error formatting column {i}: {err!r}')
                        val = None
                    self.itemDataMap[index].append('' if val is None else val)
                    self.list.SetColumnWidth(i, wx.LIST_AUTOSIZE)

                    item = self.list.GetItem(index, i)
                    item.SetMask(ULC.ULC_MASK_FONTCOLOUR | ULC.ULC_MASK_FONT)

                self.list.SetItemData(index, index)

                if self.showWarnings:
                    self.setItemIcon(index, dev)

                self.updateRow(dev)

            for i, w in enumerate(self.minWidths):
                w = w + 8
                if self.list.GetColumnWidth(i) < w:
                    self.list.SetColumnWidth(i, w)
                self.listWidth += self.list.GetColumnWidth(i)

            # FUTURE: This fudge factor may differ by platform
            self.listWidth += 8

            # if self.batteryCol is not None:
            #     self.list.SetColumnWidth(self.batteryCol, self.minWidths[self.batteryCol])

            if not self.recordersByIndex or not self.selected:
                self.OnItemDeselected(None)

            # Forget checked devices no longer in the list. Done here rather
            # than rebuilding the set, so checks made while this runs
            # (e.g., during a `wx.Yield()`) aren't lost.
            self.checkedRecorders.intersection_update(self.recordersByIndex.values())
            self.updateChecks()

        finally:
            self.SetCursor(wx.Cursor(wx.CURSOR_DEFAULT))
            logger.debug('populating list complete')


    def updateRow(self, dev: Recorder, enabled: bool = True):
        """ Update one device (row) in the list.

            :param dev: The device being updated.
            :param enabled: Use `False` to force a device to appear disabled.
        """

        if dev not in self.indicesByRecorder:
            # New device, generally shouldn't happen.
            logger.debug(f"Can't update row for {dev} (unknown index)")
            return

        index = self.indicesByRecorder[dev]
        if self.showWarnings:
            self.setItemIcon(index, dev)

        # try:
        #     status = self.recorderStatus[dev][1][0]
        # except (KeyError, IndexError) as err:
        #     logger.debug(f'recorder status error: {err!r}')
        #     status = 0

        locked, mine = isLocked(dev)
        anothers = locked and not mine
        enabled = (enabled and isOnline(dev) and not anothers and not self.isBusy(dev))
        sleeping = isSleeping(dev)

        # enable or disable the row
        # excludes button panel - do that explicitly
        item = self.list.GetItem(index)
        item.Enable(enabled)
        item.Check(dev in self.checkedRecorders)
        self.list.SetItem(item)

        font = self.defaultFont
        color = self.defaultColor

        if sleeping:
            # Sleeping/periodically online devices not disabled, but
            # drawn in gray as if they were (so checkbox still accessible)
            color = STATUS_DISPLAY[100][1]
            font = self.sleepingListFont

        for i, col in enumerate(self.columns[1:], 1):
            # Don't rebuild button panel in update
            if i == self.buttonCol:
                val = ''
                pan = self.list.GetItemWindow(index, i)
                if pan:
                    pan.updateButtons(enabled)
                else:
                    logger.error(f'Could not get button panel for index {index}')
            else:
                val = col.formatter(dev, index, i, self)

            self.list.SetItemTextColour(index, color)
            self.list.SetItemFont(index, font)
            self.itemDataMap[index][i] = val or ''


    def refreshRow(self, dev: Recorder):
        """ Update one device's row (if it is in the list), e.g., after its
            'busy' state changes. Safe to call for devices not in the list.
        """
        if not self or dev not in self.indicesByRecorder:
            return
        try:
            self.updateRow(dev)
            self.updateHeaderCheck()
        except IndexError:
            # Possible error in row population, or race condition
            logger.debug(f'IndexError refreshing row for device {dev}')


    def isBusy(self, dev: Recorder) -> bool:
        """ Is the device in use, i.e., has an open configuration window or
            a running command thread? Busy devices are shown disabled and
            are not polled for status.
        """
        return dev in self.windows or dev in self.threads


    def updateList(self, skip: bool = True):
        """ Update the statuses in the displayed list of devices. Called in
            response to a message from the device scanning thread if no
            devices have been added or removed.

            :see: OnDeviceListUpdate()

            :param skip: If `True` and `updatingDisplay` is set, return
                immediately. If `False`, ignore `updatingDisplay`.
        """
        # Bail (not block) if an update is already being handled
        # (e.g., called from a different thread)
        if skip and self.updatingDisplay.is_set():
            logger.debug('Bailing on updateList - updatingDisplay is set')
            return

        # logger.debug('entered updateList')
        for dev in self.recorderTimeouts:
            try:
                self.updateRow(dev, enabled=(dev in self.foundRecorders))
            except IndexError:
                # Possible error in row population, or race condition
                logger.debug(f'IndexError updating row for device {dev.serial}')

        self.updateChecks()


    def updateChecks(self):
        """ Apply `checkedRecorders` to the rows' checkboxes, and update the
            controls that depend on them. Unlike `updateList()`, this is
            quick and never skipped, so it is safe to call while an update
            is in progress (e.g., from an event handled during `wx.Yield()`).
        """
        if not self.checks:
            return

        for idx, dev in self.recordersByIndex.items():
            item = self.list.GetItem(idx)
            checked = dev in self.checkedRecorders
            if item.IsChecked() != checked:
                item.Check(checked)
                self.list.SetItem(item)

        checked = self.list.GetCheckedItemCount() > 0
        self.multiStreamBtn.Enable(checked)
        self.multiStartBtn.Enable(checked)
        self.multiStopBtn.Enable(checked)
        self.syncCheck.Enable(checked)
        self.updateHeaderCheck()


    def allEnabledChecked(self) -> bool:
        """ Are all enabled rows checked? `False` if no rows are enabled.
        """
        enabled = [dev for idx, dev in self.recordersByIndex.items()
                   if self.list.IsItemEnabled(idx)]
        return bool(enabled) and all(dev in self.checkedRecorders for dev in enabled)


    def updateHeaderCheck(self):
        """ Show the first column's header checkbox as checked if all
            enabled rows are checked.
        """
        if not self.checks or not self.list.GetColumnCount():
            return
        checked = self.allEnabledChecked()
        header = self.list.GetColumn(0)
        if header.IsChecked() != checked:
            header.Check(checked)
            self.list.SetColumn(0, header)


    def getSelected(self) -> Optional[Recorder]:
        """ Get the device corresponding to the selected item in the list.
        """
        if self.selected is None:
            return None
        return self.recordersByIndex.get(self.selected, None)


    def canConfigure(self, recorder: Optional[Recorder]) -> bool:
        """ Can the given device be configured?
        """
        if recorder is None:
            return False
        try:
            return bool(recorder.hasConfigInterface and recorder.config.available)
        except AttributeError as err:
            logger.debug(f'Ignoring error checking device configurability: {err!r}')
            return False


    def configureDevice(self, recorder: Recorder):
        """ Open a (nonmodal) configuration dialog for a device. If the
            device already has a configuration dialog open, it is raised.
            The device's status is not polled while its dialog is open.
        """
        dlg = self.windows.get(recorder)
        if dlg:
            dlg.Raise()
            return

        if not self.canConfigure(recorder):
            return

        try:
            self.SetCursor(wx.Cursor(wx.CURSOR_WAIT))
            dlg = openConfigDialog(recorder,
                                   parent=self,
                                   onClose=self._onConfigClosed,
                                   showAdvanced=self.showAdvanced,
                                   debug=self.DEBUG)
            if dlg:
                self.windows[recorder] = dlg
                self.refreshRow(recorder)
        finally:
            if self:
                self.SetCursor(wx.Cursor(wx.CURSOR_DEFAULT))


    def _onConfigClosed(self, dlg: ConfigDialog, result: Optional[tuple]):
        """ Callback for a configuration dialog closing.

            :param dlg: The closed `ConfigDialog`.
            :param result: The configuration results (see
                `configureRecorder()`), or `None` if cancelled.
        """
        recorder = dlg.device
        if self.windows.get(recorder) is dlg:
            self.windows.pop(recorder, None)

        if self._shutDown or not self:
            return

        self.refreshRow(recorder)

        if result:
            # Configuration was applied (`result` is `None` if cancelled).
            # Discard the instance; discovery will create a new one.
            self.forgetDevice(recorder)
            msg = result[-1]
            if msg:
                showPostConfigMessage(self, msg)

        # Guard against this dialog being closed before the call happens
        wx.CallAfter(lambda: self and not self._shutDown and self.OnUpdateTimerTick())


    def forgetDevice(self, recorder: Recorder):
        """ Delete a `Recorder` instance and its cached data, so the next
            scan creates a new instance of the device. Note: removal is by
            identity; a new instance of a device compares equal to the old.
        """
        logger.debug(f'Forgetting {recorder}')

        with _module_busy:
            # Each instance appears once per cache. `RECORDERS` keys vary
            # (DEVINFO or path hash), so find it by value.
            key = next((k for k, v in RECORDERS.items() if v is recorder), None)
            if key is not None:
                del RECORDERS[key]
            if RECORDERS_BY_SN.get(recorder.serialInt) is recorder:
                del RECORDERS_BY_SN[recorder.serialInt]

        if self.scanThread:
            self.scanThread.forgetDevice(recorder)

        self.recorders = [dev for dev in self.recorders if dev is not recorder]
        self.recorderStatus.pop(recorder, None)
        self.recorderTimeouts.pop(recorder, None)
        self.checkedRecorders.discard(recorder)
        if self.recordersByIndex.get(self.selected) is recorder:
            self.selected = None

        # Release the port (serial ports can only be opened once). Use the
        # attribute; the `command` property may create a new interface.
        command: CommandInterface = getattr(recorder, '_command', None)
        if command is not None:
            try:
                command.close()
            except Exception as err:
                logger.debug(f'Ignoring error closing {recorder} command interface: {err!r}')

        wx.CallAfter(self.populateList)


    def enableButtons(self, enabled=True):
        """ Disable/enable main dialog buttons while a command executes.
        """
        self.setClockButton.Enable(enabled)


    def startUpdater(self):
        """ Start the display updating threads and timers.
        """
        if not self.scanThreadRunning():
            interval = self.scanInterval / 1000 if self.autoUpdate else 0
            self.scanThread = DeviceScanThread(self, interval)
            self.scanThread.start()

        self.scanThread.paused.clear()
        self.updateCancelled.clear()

        if self.autoUpdate:
            self.updateTimer.Start(self.autoUpdate)


    def stopUpdater(self):
        """ Terminate the display updating threads and timers.
        """
        self.updateTimer.Stop()
        self.updateCancelled.set()

        if self.scanThreadRunning():
            self.scanThread.stop.set()


    def pauseUpdater(self):
        """ Temporarily pause the display updating. Resume it with
            `startUpdater()`.
        """
        self.updateTimer.Stop()
        if self.scanThreadRunning():
            self.scanThread.paused.set()


    def scanThreadRunning(self) -> bool:
        """ Is the device scan thread running?
        """
        return self.scanThread and self.scanThread.is_alive()


    def startThreads(self,
                     what: str,
                     devlist: list[tuple[Recorder, Callable, tuple, dict]],
                     dialog: bool = True,
                     group: bool = True,
                     timeout: float = 10.0,
                     ignore: Optional[type] = None,
                     successCallback: Optional[Callable] = None,
                     failureCallback: Optional[Callable] = None):
        """ Run commands on multiple devices, each in its own thread.

            :param what: Description of the command being run. For display
                purposes (mostly error dialogs).
            :param devlist: A list of tuples containing the device, the
                function to execute, a tuple of positional arguments for
                the function, and a dictionary of keyword arguments.
            :param dialog: If `True`, show a modal error dialog if
                any devices failed.
            :param group: If `True`, run the threads together in a
                `ThreadWatcher`.
            :param timeout: How long to wait for all threads to complete if
                executing as a group. It should typically be longer than the
                timeout for each individual command.
            :param ignore: A class of exception to exclude from the list of
                failures.
            :param successCallback: A callback function executed upon successes.
                It must take one or more `DeviceCommandThread` instances.
            :param failureCallback: A callback function executed upon failures.
                It must take one or more `DeviceCommandThread` instances.
        """
        self.SetCursor(wx.Cursor(wx.CURSOR_WAIT))
        self.enableButtons(False)

        try:
            self.updateTimer.Stop()

            # Individual threads get 'dialog' and/or callback functions callback
            # function only if singular and not part of a group. Otherwise,
            # the ThreadWatcher will handle them)
            group = group and len(devlist) > 1
            threadDialog = dialog and not group
            threadSuccess = successCallback if not group else None
            threadFailure = failureCallback if not group else None

            threads = []
            for dev, cmd, args, kwargs in devlist:
                if kwargs.get('callback', None) is None:
                    kwargs.pop('callback', None)
                kwargs.setdefault('callback', self.isDead)

                # HACK: Increase total timeout if any devices are sleeping
                if timeout and isSleeping(dev):
                    timeout = 122

                thread = DeviceCommandThread(self, dev, cmd, args=args, kwargs=kwargs,
                                             dialog=threadDialog, what=what, ignore=ignore,
                                             successCallback=threadSuccess,
                                             failureCallback=threadFailure)
                threads.append(thread)
                self.refreshRow(dev)

            if group and len(threads) > 1:
                watcher = ThreadWatcher(self, threads, what, timeout=timeout,
                                        dialog=dialog, ignore=ignore,
                                        successCallback=successCallback,
                                        failureCallback=failureCallback)
                watcher.start()
                logger.debug(f'Started {watcher}')

        finally:
            if not self.isDead():
                self.SetCursor(wx.Cursor(wx.CURSOR_DEFAULT))
                self.enableButtons(True)

                if self.autoUpdate:
                    self.updateTimer.Start(self.autoUpdate)


    def getChecked(self) -> List[Recorder]:
        """ Get the devices for all checked, enabled list items.
        """
        return [rec for rec in list(self.checkedRecorders)
                if self.list.GetItem(self.indicesByRecorder[rec]).IsEnabled()]


    def _stopRecording(self, dev, **kwargs):
        """ Helper method called from a thread. Sends the stop command and
            closes the stream (if open).
        """
        dev.command.stopRecording(**kwargs)
        try:
            dev.command.closeStream()
        except UnsupportedFeature:
            pass
        except TimeoutError:
            logger.warning(f'Timed out waiting for stream from {dev.serial} to close')


    def stopRecording(self, *devices):
        """ Stop one or more recording/streaming devices.
        """
        recorders = []
        for dev in devices:
            if not isRecording(dev):
                logger.debug(f'stopRecording skipping {dev} (not recording)')
                continue

            recorders.append((dev, self._stopRecording, (dev,), {}))
            ts, _status, msg = dev.command.status
            dev.command.status = ts, DeviceStatusCode.STOP_PENDING, msg
            self.updateRow(dev, enabled=False)

        self.startThreads('stop recording', recorders, timeout=10)


    def startRecording(self, *devices):
        """ Start one or more devices recording (assuming they can record).
        """
        recorders = []
        for dev in devices:
            # TODO: Better identification of valid devices (correct status, etc.)
            if not dev.command.canRecord:
                continue

            recorders.append((dev, dev.command.startRecording, (), {}))
            ts, _status, msg = dev.command.status
            dev.command.status = ts, DeviceStatusCode.START_PENDING, msg
            self.updateRow(dev, enabled=False)

        # TODO: Generate message/prompt if some devices can't record

        # TODO: Handle errors better?
        self.startThreads('start recording', recorders, timeout=10)


    def _startStreaming(self, dev, path, **kwargs):
        """ Helper method called from a thread. Sends the start command and
            opens the stream.
        """
        dev.command.saveStream(path)
        dev.command.startRecording(**kwargs)


    def startStreaming(self, *devices):
        """ Start one or more devices streaming (assuming they can stream).
        """
        path = self.getValidatedPath()
        if not path:
            return

        streamers = []
        for dev in devices:
            # TODO: Better identification of valid devices (correct status, etc.)
            if not dev.command.canStream:
                continue

            ts, _status, msg = dev.command.status
            dev.command.status = ts, DeviceStatusCode.START_PENDING, msg
            self.updateRow(dev, enabled=False)

            streamers.append((dev, self._startStreaming, (dev, path), {}))

        # TODO: Handle errors better
        self.startThreads('start streaming', streamers)


    def getValidatedPath(self) -> str:
        """ Validate the path in the output directory select widget.
        """
        path = ''
        try:
            path = self.savePathField.GetValue()
            if not path or not isinstance(path, str):
                self.savePathField.OnBrowse(None)

            # Try and try again; bail if there's still no path (e.g., user
            # cancelled out of browse dialog)
            path = self.savePathField.GetValue()
            if not path:
                return ''

            path = os.path.abspath(path)
            if not os.path.isdir(path):
                wx.MessageBox(f'Invalid output path\n\nThe directory "{path}"\n'
                              'does not exist.', style=wx.ICON_ERROR)
                path = ''
        except (TypeError, ValueError) as err:
            # Unexpected problem with path, just in case...
            logger.exception(f'{type(err).__name__} getting stream path: {err}')
            wx.MessageBox(f'Invalid output path\n\nThe directory "{path}"\n'
                          'is invalid.', style=wx.ICON_ERROR)
            path = ''

        return path


    def clearRecorderCache(self):
        """ Clear cached recorder information and remove remote recorders
            from the caches.
        """
        try:
            self.pauseUpdater()
            if self.scanThreadRunning():
                self.scanThread.clearCache()
            with _module_busy:
                self.recorders = [dev for dev in self.recorders
                                  if not isinstance(dev._command, MQTTCommandInterface)]
                self.recordersByIndex.clear()
                self.indicesByRecorder.clear()
                self.recorderStatus.clear()
                self.recorderTimeouts.clear()
                # RECORDERS.clear()
        finally:
            self.startUpdater()


    def selectBroker(self):
        """ Open the broker selection dialog. The selected `MQTTConnector`
            is communicated back via an `EVT_BROKER_SELECTED` event.
        """
        self.connectFailTimer.Stop()
        self.disconnectTimer.Stop()
        self.setBrokerMessage('')

        try:
            self.SetCursor(wx.Cursor(wx.CURSOR_ARROWWAIT))
            self.pauseUpdater()
            with BrokerDialog(self, finder=self.finder, defaultBroker=self.defaultBroker) as dlg:
                dlg.ShowModal()
        finally:
            self.startUpdater()
            self.SetCursor(wx.Cursor(wx.CURSOR_DEFAULT))


    def getDefaultBroker(self):
        """ Start a `BrokerConnectThread` to find the default broker. The
            `MQTTConnector` is communicated back via an `EVT_BROKER_SELECTED`
            event.
        """
        self.brokerNameField.SetValue(self.defaultBroker)
        if self.remoteChecked and self.defaultBroker:
            self.remoteCheck.SetValue(True)
            self.remoteCheck.Enable(False)
            _thread = BrokerConnectThread(self, self, self.defaultBroker)


    def setBrokerMessage(self, message: str, error=False):
        """ Set the broker status message text.

            :param message: Message text.
            :param error: If `True`, use the error font color and show
                message with a warning icon.
        """
        if error:
            color = self.textColorError
            message = f'⚠ {message}'
        else:
            color = self.textColorNormal

        self.brokerMessageText.SetForegroundColour(color)
        self.brokerMessageText.SetLabel(message)


    def setBroker(self,
                  connector: Optional[MQTTConnector],
                  info: Dict[str, Any] = None):
        """ Set the broker to use.

            :param connector: A `MQTTConnector` connected to a broker.
            :param info: A copy of the data returned by `findBrokers()` or
                `getBroker()`
        """
        self.remoteCheck.Enable()
        try:
            logger.debug(f'selected broker: {connector}')
            self.pauseUpdater()
            self.updatingDisplay.set()

            if self.connector:
                self.connector.connectCallback = None
                self.connector.disconnectCallback = None
                self.connector.updateCallback = None
                self.connector.disconnect()

            if connector:
                self.brokerNameField.SetValue(connector.name)
                connector.updateCallback = self.onMqttUpdate

                tt = ''
                if info is not None:
                    tt = "{name}.{serviceType}\nIP {host[0]}, port {port}".format(**info)
                self.brokerNameField.SetToolTip(tt)
            else:
                self.brokerNameField.SetValue('')
                self.brokerNameField.SetToolTip('')

            self.connector = connector
            self.brokerInfo = info
            self.clearRecorderCache()
            self.recorders = [dev for dev in self.recorders
                              if not isinstance(dev._command, MQTTCommandInterface)]

        finally:
            self.updatingDisplay.clear()
            self.startUpdater()

        wx.CallAfter(self.populateList)


    # =======================================================================
    # Callbacks (not wxPython events)
    # =======================================================================

    def isDead(self) -> bool:
        """ Callback function that indicates the dialog is still working.
            Primarily for use as a callback in threads sending commands
            to devices.
        """
        # TODO: This may need more work
        return (not self.updateTimer.IsRunning()
                and not self.scanThreadRunning())


    def onMqttUpdate(self, data, connector: Optional[MQTTConnector] = None):
        """ Callback function executed when the `MQTTConnector` receives
            a state update from the Device Manager.
        """
        logger.debug(f'onMqttUpdate({data!r}, {connector!r})')
        if self.scanThreadRunning() and connector == self.connector:
            self.scanThread.onUpdate(data)


    # =======================================================================
    # wxPython Event handling
    # =======================================================================

    def _updateTimeouts(self):
        now = time()
        self.foundRecorders = self.scanThread.getDevices()
        for dev in self.foundRecorders:
            self.recorderTimeouts[dev] = (
                now + self.MQTT_TIMEOUT if isinstance(dev._command, MQTTCommandInterface)
                else now + self.SERIAL_TIMEOUT
            )
            wx.Yield()
        self.recorderTimeouts = {k: v for k, v in self.recorderTimeouts.items() if now < v}


    def OnUpdateTimerTick(self, _evt: Optional[wx.TimerEvent] = None):
        """ Handle the device-scanning timer ticking.

            todo: move most of the work where lags occur into `DeviceScanThread.scan()`?
        """
        # A lag in this method longer than the update interval can result in
        # this getting called multiple times. Don't block, just bail.
        if self.updatingDisplay.is_set():
            logger.debug('Bailing from DeviceDialog.OnUpdateTimerTick - updatingDisplay is set')
            return

        try:
            # logger.debug('>>> entering updateTimer tick handler')
            now = time()
            self.updatingDisplay.set()

            drivesChanged = deviceChanged(recordersOnly=False)
            # logger.debug(f'=== 0: in updateTimer tick handler after {time() - now:.4f} seconds (post deviceChanged)')

            # wx.Yield()

            self._updateTimeouts()
            # logger.debug(f'=== 1: in updateTimer tick handler after {time() - now:.4f} seconds (post scanThread.getDevices)')

            # wx.Yield()

            new = list(self.recorderTimeouts)
            foundChanged = set(new) != set(self.recorders)
            self.recorders = new
            # logger.debug(f'=== 2: in updateTimer tick handler after {time() - now:.4f} seconds (post timeout filter)')

            scanInterval = self.scanInterval / 1000
            if not self.HasFocus():
                scanInterval *= 2
            if self.scanThread:
                self.scanThread.interval = scanInterval
            newStatus = self.scanThread.getDeviceStatuses()
            statusChanged = newStatus != self.recorderStatus or now - self.lastUpdate > 3
            self.recorderStatus = newStatus
            # logger.debug(f'=== 3: in updateTimer tick handler after {time() - now:.4f} seconds (post getDeviceStatus)')

            if foundChanged:
                # Repopulate list
                logger.debug(f'scan {self.updateCount}: (re-)building list')
                self.populateList()

            elif drivesChanged or statusChanged:
                # update list
                # logger.debug(f'scan {self.updateCount}: updating list')
                self.lastUpdate = now
                self.updateList(skip=False)

            if self.updateCount == 0:
                # First update; resize to fit list contents
                logger.debug('first update, fitting list to width')
                self.SetSize((self.listWidth + (sc.GetDialogBorder(self) * 4), -1))
        finally:
            self.updatingDisplay.clear()

        self.updateCount += 1
        # logger.debug(f'<<< exiting updateTimer tick handler after {time() - now:.4f} seconds')


    def OnColClick(self, evt):
        # Required by ColumnSorterMixin
        evt.Skip()


    def OnItemSelected(self, evt):
        """ Handle list item (row) selection.
        """
        logger.debug('OnItemSelected')
        self.selected = self.list.GetItemData(evt.Index)
        if self.listMsgs[self.selected] is not None:
            self.infoText.SetLabel(self.listMsgs[self.selected])

        if self.selected not in self.recordersByIndex:
            logger.error(f'Could not get selected recorder with index {self.selected}!')
            evt.Skip()
            return

        recorder = self.recordersByIndex[self.selected]
        if recorder.canRecord:
            self.recordButton.SetToolTip(self.RECORD_ENABLED)
            self.recordButton.Enable(True)
        else:
            self.recordButton.SetToolTip(self.RECORD_UNSUPPORTED)
            self.recordButton.Enable(False)

        evt.Skip()


    def OnItemDeselected(self, evt):
        """ Handle list item (row) deselection.
        """
        self.selected = None
        if self.showWarnings:
            self.infoText.SetLabel("\n")
        else:
            self.infoText.SetLabel("")

        self.recordButton.Enable(False)
        self.recordButton.SetToolTip(self.RECORD_UNSELECTED)

        if evt is not None:
            evt.Skip()


    def OnListMouseMotion(self, evt):
        """ Handle mouse movement, updating the tool tips, etc.
            This determines the list item under the mouse and shows the
            appropriate tool tip, if any
        """
        if not self.recordersByIndex or not self.tooltipFrame or self.menuOpen.is_set():
            evt.Skip()
            return

        self.tooltipFrame.timer.Stop()
        self.tooltipFrame.Hide()

        index, _ = self.list.HitTest(evt.GetPosition())
        if index != wx.NOT_FOUND:
            item = self.list.GetItemData(index)

            # Everything here on is part of ULC tooltip workaround.
            self.tooltipFrame.device = self.recordersByIndex[index]
            self.tooltipFrame.setText(self.listToolTips[item])
            self.lastToolTipItem = index
            if not self.tooltipFrame.IsShown():
                self.tooltipFrame.timer.StartOnce(self.tooltipFrame.TOOLTIP_TIME_MS)

        evt.Skip()


    def OnListRightClick(self, evt):
        """ Handle a right click on a list item and show its context menu.
        """
        if not self.recordersByIndex or not self.tooltipFrame:
            logger.debug(f'🛈 OnListRightClick: no recorders or no tooltipFrame, ignoring')
            evt.Skip()
            return

        index, _ = self.list.HitTest(evt.GetPosition())
        if index != wx.NOT_FOUND:
            try:
                self.pauseUpdater()
                self.updatingDisplay.set()
                self.menuOpen.set()

                self.tooltipFrame.timer.Stop()
                self.tooltipFrame.Hide()

                try:
                    device = self.recordersByIndex[index]
                except IndexError:
                    logger.error(f'OnListRightClick: No Recorder at index {index}, '
                                 f'list coordinates {evt.GetPosition()}!')
                    return

                logger.debug(f'🛈 OnListRightClick: showing context menu')
                menu = ListContextMenu(self, device, self.list, index)
                self.PopupMenu(menu)
                menu.Destroy()

            finally:
                self.menuOpen.clear()
                self.updatingDisplay.clear()
                self.startUpdater()
        else:
            logger.debug(f'🛈 OnListRightClick: Index for coordinates {evt.GetPosition()} not found!')

        evt.Skip()


    def OnExitWindow(self, evt):
        """ Handle the mouse leaving the window.
        """
        if self.tooltipFrame:
            self.tooltipFrame.timer.Stop()
            self.tooltipFrame.Hide()
        evt.Skip()


    def OnShow(self, evt):
        """ Handle dialog being shown/hidden.
        """
        if evt.IsShown():
            if self.remote:
                checked = self.remoteCheck.GetValue()
                self.showBrokerSelection(checked)
                wx.CallAfter(self.getDefaultBroker)

            wx.CallAfter(self.OnUpdateTimerTick)
            self.startUpdater()

        else:
            self.pauseUpdater()
            if self.tooltipFrame:
                self.tooltipFrame.timer.Stop()
                self.tooltipFrame.Hide()

            self.updatePrefs()

            # Make sure all recorders are shut down; prevents a sporadic serial port
            # conflict when the dialog is opened again.
            for d in endaq.device.RECORDERS.values():
                if d.hasCommandInterface:
                    d.command.close()
            endaq.device.RECORDERS.clear()

        evt.Skip()


    def OnThreadComplete(self, evt):
        """ Handle a single thread completion event, posted by a `DeviceCommandThread`.
        """
        # The DeviceCommandThread passes itself to the handler
        thread: DeviceCommandThread = evt.thread

        # XXX: Show reduced console spam, remove later
        if 'updateDeviceStatus' not in repr(thread):
            logger.debug(f'EVT_THREAD_COMPLETE posted from {thread!r}')

        try:
            if self.threads.get(thread.device, None) == thread:
                self.threads.pop(thread.device)
                self.refreshRow(thread.device)
        except (KeyError, TypeError, ValueError):
            pass

        if thread.completed.is_set():
            if thread.successCallback:
                thread.successCallback(thread.device)
            return

        msg = makeThreadErrorMessage(thread)  # Also writes errors to log

        if thread.ignore and isinstance(thread.failure, thread.ignore):
            return

        if thread.failed.is_set() and thread.failureCallback:
            thread.failureCallback(thread.device)

        if thread.dialog:
            wx.MessageBox(f'An error occurred while attempting to {thread.what} on {msg}.',
                          "Device Error", parent=self,
                          style=wx.OK | wx.ICON_ERROR)


    def OnThreadsComplete(self, evt):
        """ Handle a multiple thread completion event, posted by a `ThreadWatcher`.
            In the event of a timeout, some of its threads may still be alive.
        """
        # The ThreadWatcher passes itself to the handler
        watcher: ThreadWatcher = evt.watcher
        logger.debug(f'EVT_THREADS_COMPLETE posted from {watcher!r}')

        if not watcher.dialog:
            # No notification
            return

        ignore: Exception = watcher.ignore
        failures: List[str] = []
        failedDevs: List[Recorder] = []
        successfulDevs: List[Recorder] = []

        for t in watcher.threads:
            if t.completed.is_set():
                successfulDevs.append(t.device)
                continue
            elif t.failed.is_set():
                if ignore and isinstance(t.failure, ignore):
                    continue
                else:
                    failedDevs.append(t.device)

            failures.append((t.device.serial, f"\u2022 {makeThreadErrorMessage(t)}"))

        if self.isDead():
            return

        if successfulDevs and watcher.successCallback:
            watcher.successCallback(*successfulDevs)
        if failedDevs and watcher.failureCallback:
            watcher.failureCallback(*failedDevs)

        if failures:
            failures.sort(key=lambda x: x[0])
            display = '\n'.join(x[1] for x in failures)
            msg = (f"{watcher.what.capitalize()} did not complete on all devices\n\n"
                   "The action was unsuccessful on these recorders:\n\n"
                   f"{display}")

            wx.MessageBox(msg, "Device Error", parent=self,
                          style=wx.OK | wx.ICON_ERROR)


    def shutDown(self):
        """ Shut down threads, timers, and any broker connection this
            window made. Safe to call more than once.
        """
        logger.debug(f'🛈 Shutting down, {self._shutDown=}')

        if self._shutDown:
            return
        self._shutDown = True

        self.stopUpdater()
        self.connectFailTimer.Stop()
        self.disconnectTimer.Stop()

        if self.tooltipFrame:
            self.tooltipFrame.timer.Stop()
            self.tooltipFrame.Hide()

        if self.finder:
            self.finder.stop()

        if self.connector:
            # Remove or restore callbacks
            (self.connector.updateCallback,
             self.connector.connectCallback,
             self.connector.disconnectCallback) = self._initialCallbacks
            # Disconnect if the connection wasn't pre-existing (i.e., the
            # same as the one provided as the `connector` kwarg)
            if self.connector != self._initialConnector:
                self.connector.disconnect()

        # Shut down all persistent MDNSFinder instances
        # FUTURE: (this should probably be a function in endaq.device.mqtt.discovery)
        for finder in endaq.device.mqtt.discovery.MDNS_FINDERS.values():
            finder.stop()


    def OnClose(self, evt: wx.CloseEvent):
        """ Handle the window being closed. Open configuration dialogs are
            closed first; if the user declines to discard changes in
            one, closing is vetoed (if possible).
        """
        logger.debug(f'🛈 OnClose: checking for unsaved config changes')

        for dlg in list(self.windows.values()):
            if not dlg:
                continue
            if not dlg.closeForParent() and evt.CanVeto():
                evt.Veto()
                dlg.Raise()
                return

        logger.debug(f'🛈 OnClose: attempting to close {len(self.windows)} config windows')
        self._closeConfigWindows()
        self.shutDown()
        self.Destroy()


    def _closeConfigWindows(self):
        """ Unconditionally close any remaining configuration dialogs
            (discarding changes).
        """
        for dlg in list(self.windows.values()):
            if dlg:
                dlg.configData = None
                dlg._finishNonmodal()
        self.windows.clear()


    def OnDestroy(self, evt):
        """ Handle the window being destroyed. Catches the case where a
            parent window destroys it without it being closed first.
        """
        if evt.GetEventObject() is self:
            self._closeConfigWindows()
            self.shutDown()
        evt.Skip()


    def OnSetClocks(self, _evt=None):
        """ Set all clocks. Used as an event handler.
        """
        logger.debug('🛈 Set clocks button pressed')

        devices = [(rec, rec.setTime, (), {'callback': None})
                   for rec in self.recordersByIndex.values()]
        self.startThreads('set the clock', devices)


    def OnStartRecording(self, evt):
        """ Handle a device list 'record' button or menu item selection.

            :param evt: The event generated by a dialog 'Record' button, or
                an `EVT_RECORD_BUTTON` event from a row in the list.
        """
        logger.debug('starting recording...')

        self.updateTimer.Stop()
        # TODO: Make sure updating threads all stopped?

        try:
            # If EVT_RECORD_BUTTON, get device from event, otherwise use selected
            recorder = getattr(evt, 'device', None)
            stop = getattr(evt, 'stop', False)
            if not recorder:
                recorder = self.recordersByIndex.get(self.selected, None)
            if recorder and recorder.canRecord:
                if stop:
                    self.stopRecording(recorder)
                else:
                    self.startRecording(recorder)
        finally:
            if self.autoUpdate:
                self.updateTimer.Start(self.autoUpdate)


    def OnStartStreaming(self, evt):
        """ Handle a device list 'stream' button or menu item selection.
            This is for a single device.
        """
        logger.debug('starting stream...')

        self.updateTimer.Stop()
        # TODO: Make sure updating threads all stopped?

        try:
            # If EVT_STREAM, get device from event, otherwise use selected
            dev = getattr(evt, 'device', None)
            if not dev:
                dev = self.recordersByIndex.get(self.selected, None)
            if dev and dev.command.canStream:
                self.startStreaming(dev)
        finally:
            if self.autoUpdate:
                self.updateTimer.Start(self.autoUpdate)


    def OnLockDevice(self, evt):
        """ Handle a device list 'lock' button or menu item selection.
        """
        device = evt.device
        clear = getattr(evt, 'clear', False)
        force = getattr(evt, 'force', False)

        logger.debug(f'🛈 OnLockDevice: attempting to lock/unlock {device}')

        setWaking(device)
        locked, mine = isLocked(device)

        if locked and not mine and not force:
            logger.debug(f'Tried to unlock {device.serial}, claimed by another')
            return

        current = device.command.getLockID() if force else None

        if clear:
            logger.debug(f'Clearing lock on device {device.serial}')
            DeviceCommandThread(self, device, device.command.clearLockID,
                                kwargs={'current': current},
                                what='releasing the lock')
        else:
            logger.debug(f'Setting lock on device {device.serial}')
            DeviceCommandThread(self, device, device.command.setLockID,
                                kwargs={'current': current},
                                what='settomg the lock')

        wx.CallAfter(self.updateList)


    def OnBlink(self, evt):
        """ Handle a device list 'blink LEDs' button or menu item selection.
        """
        device = evt.device
        setWaking(device)

        logger.debug(f'Sending Blink to {device}')
        DeviceCommandThread(self, device, device.command.blink)


    def OnConfigButton(self, evt):
        """ Handle a device list 'configure' button or menu item selection.
        """
        logger.debug(f'Handling config event for {evt.device}')
        self.configureDevice(evt.device)


    def OnRebootDevice(self, evt):
        """ Handle the 'reboot' button or menu item selection.
        """
        promptDeviceReboot(evt.device, self)


    def OnShutdownDevice(self, evt):
        """ Handle the 'shutdown' button or menu item selection.
        """
        promptDeviceShutdown(evt.device, self)


    def OnStartAllRecorders(self, evt):
        """ Send the 'start recording' command to all devices.

            This is placeholder for future functionality. It may or may not
            ever be implemented.
        """
        # If/when this is implemented, it will be like `OnSetClocks()`
        logger.warning("OnStartAllRecorders() is not implemented (yet)!")
        evt.Skip()


    def _multiWarning(self,
                      title: str,
                      action: str,
                      devs: List[Recorder],
                      checked: List[Recorder],
                      pref: str):
        """ Show a hideable warning if not all checked devices can do
            something.

            :param title: Dialog caption.
            :param action: The action (e.g., "streaming data")
            :param devs: The devices that *can* do the action.
            :param checked: All checked devices.
            :param pref: The name of the preference set if the user clicks
                "Don't show again". It will get the suffix "Any" if `devs`
                is empty or "All" if `devs` is shorter than `checked`.
        """
        if len(checked) > len(devs):
            if not devs:
                msg = ("No capable devices selected.\n\n"
                       f"None of the checked devices are capable of {action}.")
                pref += "Any"
            else:
                msg = ("Not all selected devices could be started.\n\n"
                       f"{len(devs)} out of {len(checked)} devices are capable of "
                       f"{action}.\nOnly those that can have been started.")
                pref += "All"

            ask(msg, title, pref, self.prefs, parent=self)


    def OnStartSelected(self, _evt):
        """ Handle the 'Start Checked' button press event.
        """
        checked = self.getChecked()
        devs = [(rec, rec.command.startRecording, (), {})
                   for rec in checked if rec.command.canRecord]

        # TODO: Handle errors better
        if devs:
            self.startThreads('start recording', devs)

        self._multiWarning("Start Checked", "recording on command",
                           devs, checked, "ask.cantStart")


    def OnStreamSelected(self, _evt):
        """ Handle the 'Stream from Checked' button press event.
        """
        checked = self.getChecked()
        canStream = [dev for dev in checked if dev.command.canStream]

        if canStream:
            self.startStreaming(*canStream)

        # NB: The "ask" prefix on the pref name is for enDAQ Lab compatibility
        # (it uses it to identify what to reset when clearing hidden dialogs)
        self._multiWarning("Stream from Checked", "streaming data",
                           canStream, checked, "ask.cantStream")


    def OnStopSelected(self, _evt):
        """ Stop all checked devices.
        """
        # TODO: Better identification of valid devices (correct status, etc.)
        devices = [(rec, self._stopRecording, (rec,), {})
                   for rec in self.getChecked()
                   if rec.command.canRecord]

        # TODO: Handle errors better
        self.startThreads('stop recording/streaming', devices, ignore=CommandError)


    def OnItemChecked(self, evt):
        """ Handle an item check.
        """
        item = evt.GetItem()
        idx = evt.GetIndex()
        if idx < 0:
            logger.debug(f'OnItemChecked {idx=} (bad)')
            evt.Skip()
            return
        dev = self.recordersByIndex[idx]
        if item.IsChecked():
            logger.debug(f'🛈 Checked {dev} {idx=}')
            self.checkedRecorders.add(dev)
        else:
            try:
                self.checkedRecorders.remove(dev)
                logger.debug(f'🛈 Unchecked {dev} {idx=}')
            except KeyError:
                pass
        self.updateChecks()
        evt.Skip()


    def OnSavePathPicked(self, _evt):
        """ Handle an output directory being chosen.
            Note: called with every keystroke in the `DirBrowseButton`
        """
        logger.debug(f'🛈 OnSavePathPicked()')
        pass
        # self.saveCheck.SetValue(True)


    def OnHeaderChecked(self, _evt):
        """ Handle the first column's header checkbox being clicked. If all
            enabled rows are checked, uncheck everything; otherwise, check
            all enabled rows.
        """
        if self.allEnabledChecked():
            logger.debug('Column header checkbox: uncheck all')
            self.checkedRecorders.clear()
        else:
            logger.debug('Column header checkbox: check all')
            for idx, dev in self.recordersByIndex.items():
                if self.list.IsItemEnabled(idx):
                    self.checkedRecorders.add(dev)
        self.updateChecks()


    # =======================================================================
    # MQTT-related events
    # =======================================================================

    def OnRemoteCheckChanged(self, _evt):
        """ Handle the 'remote' checkbox changing. Also used to update
            things on startup.
        """
        self.connectFailTimer.Stop()
        self.disconnectTimer.Stop()
        self.setBrokerMessage('')

        checked = self.remoteCheck.GetValue()
        self.showBrokerSelection(checked)
        if checked:
            logger.debug(f'🛈 OnRemoteCheckChanged: Checked')
            self.selectBroker()
        else:
            logger.debug(f'🛈 OnRemoteCheckChanged: Unchecked')
            self.setBroker(None)


    def OnBrokerSelect(self, _evt):
        """ Handle the broker 'Select...' button press.
        """
        logger.debug(f'🛈 Broker select button pressed')
        self.selectBroker()


    def OnBrokerSelected(self, evt):
        """ Handle an MQTT broker selection.
        """
        # self.brokerPane.Enable()
        self.showBrokerSelection()
        connector = getattr(evt, 'connector', None)
        info = getattr(evt, 'info', None)

        logger.debug(f'OnSetBrokerSelected() -> {info}')
        self.setBroker(connector, info)


    def OnMQTTConnecting(self, _evt):
        """ Handle the `BrokerConnectThread` starting.
        """
        # self.brokerPane.Disable()
        self.showBrokerSelection(False)
        self.disconnectTimer.Stop()
        self.setBrokerMessage('Connecting...')
        self.connectFailTimer.StartOnce(CONNECT_FAIL_TIMEOUT_MS)


    def OnMQTTConnected(self, _evt):
        """ Handle a MQTT client connection event, posted by
            `MQTTConnector.connectCallback`.
        """
        self.connectFailTimer.Stop()
        self.disconnectTimer.Stop()
        # self.brokerPane.Enable()
        self.showBrokerSelection()
        self.setBrokerMessage('Connected')


    def OnMQTTDisconnected(self, _evt):
        """ Handle a MQTT client disconnection event, posted by
            `MQTTConnector.disconnectCallback`.
        """
        self.connectFailTimer.Stop()
        # self.brokerPane.Enable()
        self.showBrokerSelection()
        self.setBrokerMessage('Disconnected')
        self.disconnectTimer.StartOnce(DISCONNECT_TIMEOUT_MS)


    def OnMQTTError(self, evt):
        """ Handle a MQTT error event.
        """
        self.connectFailTimer.Stop()
        self.disconnectTimer.Stop()
        self.showBrokerSelection()
        self.remoteCheck.Enable()
        self.setBrokerMessage(evt.message, error=True)


    def OnDisconnectTimer(self, _evt):
        try:
            logger.debug(f'Broker disconnected too long, removing MQTT devices')
            self.pauseUpdater()
            self.updatingDisplay.set()
            self.clearRecorderCache()
            self.recorders = [dev for dev in self.recorders
                              if not isinstance(dev._command, MQTTCommandInterface)]
        finally:
            self.updatingDisplay.clear()
            self.startUpdater()

        wx.CallAfter(self.populateList)


    def OnConnectFailTimer(self, _evt):
        """ Handle a contingency timeout event (i.e., the `BrokerConnectThread`
            failed in some unexpected way).
        """
        evt = EvtMQTTError("Timed out starting broker connection")
        wx.PostEvent(self, evt)


# ===========================================================================
#
# ===========================================================================

def showPostConfigMessage(parent: DeviceSelectionDialog, message: str):
    """ Display the message produced after configuring a device.

        :param parent: The parent `DeviceSelectionDialog`.
        :param message: The message text.
    """
    wx.MessageBox(message, "Configuration Complete", parent=parent,
                  style=wx.OK | wx.ICON_INFORMATION)


def showDeviceDialog(title: str = "Device Control",
                     parent: Optional[wx.Window] = None,
                     **kwargs) -> DeviceSelectionDialog:
    """ Create and show a (non-modal) device-selection dialog. Returns
        immediately; the dialog destroys itself when closed. Devices are
        configured from within the dialog.

        :param title: The dialog's title.
        :param parent: The parent window, or `None`.
        :keyword filter: An optional function to exclude devices from the
            list. It should take a `Recorder` as an argument, and return a
            boolean.
        :keyword autoUpdate: A number of milliseconds to delay between
            checks for changes to attached recorders. 0 will never
            automatically refresh. Default is 500 ms.
        :keyword scanInterval: The number of milliseconds between
            scans for new devices. Default is 4000 ms.
        :keyword showWarnings: If `False`, battery age and calibration
            expiration warnings will not be shown for selected devices.
            Default is `True`.
        :keyword showConnection: If `True`, the connection type icon
            (USB, Wi-Fi, Bluetooth) will be shown on the left side of
            each devices' row.
        :keyword showAdvanced: If `True`, show additional columns of
            information (hardware/firmware version, etc.). Default is
            `False`.
        :keyword hideClock: If `True`, the "Set all clocks" button will be
            hidden. Default is `False`.
        :keyword icon: A `wx.Icon` for the dialog (for platforms that support
            title bar icons). `None` (default) will use the package default.
            `False` will show no icon.
        :keyword tooltips: If `True` (default), show list tooltips containing
            all important device infomation.
        :keyword checks: If `True`, show checkboxes for each device.
        :keyword remote: If `True`, show the MQTT broker selection field.
        :keyword remoteChecked: The initial state of the 'use remote'
            checkbox, if `remote` is `True`. `True` by default.
        :keyword broker: The name of the default, initially selected broker.
            `None` will select the first found.
        :keyword connector: An existing `endaq.device.mqtt.MQTTConnector`
            instance, if one was already created.
        :keyword showSave: If `True`, show the save path selector.
        :keyword savePath: The default save path for streams.
        :return: The `DeviceSelectionDialog`.
    """
    # XXX: REMOVE
    # kwargs['prefs'] = {'broker': 'Gateway G0020359', 'remoteChecked': False, 'savePath': 'C:\\Users\\dstokes\\Downloads\\streams'}
    dlg = DeviceSelectionDialog(parent, -1, title=title, **kwargs)
    dlg.Show()
    return dlg
