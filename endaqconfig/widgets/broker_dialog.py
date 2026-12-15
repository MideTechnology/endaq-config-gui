from contextlib import suppress
from dataclasses import asdict
from typing import Any, Dict, List, Optional

import wx
import wx.lib.sized_controls as sc

from endaq.device.mqtt.discovery import MDNSFinder, MDNSInfo

from endaqconfig.widgets import events
from endaqconfig.widgets.shared import parseIP
from endaqconfig.widgets.spinner import Spinner
from endaqconfig.widgets.threads import BrokerConnectThread

import logging
logger = logging.getLogger(__name__)


class BrokerDialog(sc.SizedDialog):
    """
    A dialog for connecting to an MQTT broker, either by selecting one that's
    advertised or 'manually' entering a broker IP address.
    """


    # noinspection unused-parameter
    def __init__(self,
                 parent,
                 root=None,
                 finder=None,
                 defaultBroker=None,
                 defaultAddress='localhost:1883',
                 defaultField=0,
                 clientArgs: Dict[str, Any] = None,
                 connectArgs: Dict[str, Any] = None,
                 **kwargs):
        """
        A dialog for connecting to an MQTT broker, either by selecting
        one that's advertised or 'manually' entering a broker IP address.

        :param parent: The parent window/dialog. Can be `None`.
        :param root: The 'root' dialog, i.e., `DeviceSelectionDialog`, in case
            `parent` isn't it (`parent` might be a child of the root dialog).
            `None` (default) will use `parent`.
        :param defaultBroker: The default advertised broker name. If `None` or it
            cannot be found, the first one in the list will be selected.
        :param defaultAddress: The default text in the broker address field.
        :param defaultField: The initial radio button selected, 0 for advertised,
            1 for manually-entered IP address.
        :param scantime: The minimum time (in seconds) to scan for brokers. If
            any brokers are discovered in this time, they will be returned.
        :param timeout: The maximum time (in seconds) to scan for brokers, if
            none were found in `scantime`.
        :param callback: A function to call repeatedly while scanning. If the
            callback returns `True`, the wait for a response will be cancelled.
            The callback function should require no arguments.
        """
        self.root = root or parent
        self.defaultBroker = defaultBroker
        self.defaultAddress = defaultAddress
        self.clientArgs = clientArgs
        self.connectArgs = connectArgs
        super().__init__(parent, -1, "Select MQTT Broker",
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)

        if finder is None:
            self.finder = MDNSFinder(keepalive=1200)
            self.ownFinder = True
        else:
            self.finder = finder
            self.ownFinder = False

        self.finder.start()

        self.brokers: Dict[str, MDNSInfo] = {}
        self.names: List[str] = []
        self.thread = None

        self.activeGroup = defaultField
        self.initUI()


    # noinspection PyUnresolvedReferences
    def initUI(self):
        """ Construct the UI.
        """
        outerpane = self.GetContentsPane()
        outerpane.SetSizerType('vertical')
        pane = sc.SizedPanel(outerpane, -1)
        pane.SetSizerType('form')
        pane.SetSizerProps(expand=True, proportion=1)

        # First group: Select mDNS-advertised broker
        self.brokerRB = wx.RadioButton(pane, -1, 'Advertised Broker:', style=wx.RB_GROUP)
        self.brokerRB.SetSizerProps(valign='center')
        self.brokerRB.SetToolTip('Select an mDNS advertised broker by name')
        self.adpane = sc.SizedPanel(pane, -1)
        self.adpane.SetSizerType('vertical')
        self.adpane.SetSizerProps(expand=True, proportion=1)
        self.brokerList = wx.ListBox(self.adpane, -1,
                                     style=wx.LB_SINGLE | wx.LB_OWNERDRAW)
        self.brokerList.SetSizerProps(expand=True, proportion=1)
        self.brokerInfo = wx.StaticText(self.adpane, -1, ' '*40)
        self.brokerInfo.SetSizerProps(expand=True, border=(['bottom', 'left'], 4), halign='center')
        self.brokerInfo.Enable(False)

        # Second group: Enter IP address explicitly
        self.ipRB = wx.RadioButton(pane, -1, 'Broker Address:')
        self.ipRB.SetSizerProps(valign='center')
        self.ipRB.SetToolTip('Enter the address of a non-advertised broker')
        self.ipField = wx.TextCtrl(pane, -1, self.defaultAddress)
        self.ipField.SetSizerProps(expand=True)
        self.ipField.SetToolTip('Enter a broker hostname or IP address\n'
                                "You may specify a non-standard port using ':' and the port number")

        # Connection error/bad address message
        self.errorText = wx.StaticText(outerpane, -1, ' '*40)
        self.errorText.SetSizerProps(expand=True, border=(['top'], 8), halign='center')
        self.textColorNormal = self.errorText.GetForegroundColour()
        self.textColorError = wx.RED

        # Bottom buttons: Connect (OK) and Cancel
        buttonpane = sc.SizedPanel(outerpane, -1)
        buttonpane.SetSizerType("horizontal")
        buttonpane.SetSizerProps(expand=True)
        sc.SizedPanel(buttonpane, -1).SetSizerProps(proportion=1)  # Spacer
        self.spinner = Spinner(buttonpane, timeout=1000)
        self.spinner.SetSizerProps(border=(['top', 'right'], 4))
        self.connectBtn = wx.Button(buttonpane, -1, 'Connect')
        self.connectBtn.SetSizerProps(halign="right")
        wx.Button(buttonpane, wx.ID_CANCEL).SetSizerProps(halign="right")

        self.Bind(wx.EVT_SHOW, self.OnShow)
        self.connectBtn.Bind(wx.EVT_BUTTON, self.OnConnectButton)
        self.Bind(wx.EVT_LISTBOX, self.OnBrokerChoice)
        self.Bind(wx.EVT_RADIOBUTTON, self.OnRadioButton)
        self.enableGroup(self.activeGroup)

        self.connectFailTimer = wx.Timer(self)
        self.connectThread = None

        self.Bind(events.EVT_MQTT_CONNECTING, self.OnMQTTConnecting)
        self.Bind(events.EVT_BROKER_SELECTED, self.OnBrokerSelected)
        self.Bind(events.EVT_MQTT_ERROR, self.OnMQTTError)
        self.Bind(wx.EVT_TIMER, self.OnConnectFailTimer, id=self.connectFailTimer.GetId())
        self.Bind(events.EVT_BROKER_UPDATE, self.OnBrokerUpdate)

        self.Fit()
        self.SetMinSize((400, 240))
        # self.SetMaxSize((1000, self.GetSize().height))
        self.SetSize((500, self.GetSize().height))


    def enableGroup(self, groupNo):
        """ Explicitly set the radio buttons: 0 for advertised, 1 for
            manually-entered IP address.
        """
        self.activeGroup = groupNo
        self.adpane.Enable(groupNo == 0)
        self.ipField.Enable(groupNo == 1)


    def getSelectedName(self) -> Optional[str]:
        """ Get the name of the selected broker.
        """
        idx = self.brokerList.GetSelection()
        if idx != wx.NOT_FOUND:
            return self.brokerList.GetString(idx)
        return None


    def brokerUpdateCallback(self, brokers):
        """ Function called by the `MDNSFinder` when the broker list changes.
        """
        evt = events.EvtBrokerUpdate(brokers=brokers)
        wx.PostEvent(self, evt)


    def setBrokers(self, brokers):
        """ Get advertised brokers and update the list.
        """
        try:
            self.SetCursor(wx.Cursor(wx.CURSOR_ARROW))
            self.Enable(False)
            self.spinner.Start()
            self.setMessage('')

            self.brokers = {b.name: b for b in brokers
                            if b.properties.get(b'protocol', b'mqtt') == b'mqtt'}
            self.names = sorted(self.brokers)
            self.brokerList.Set(self.names)

            if self.defaultBroker in self.names:
                self.brokerList.SetSelection(self.names.index(self.defaultBroker))
            elif self.names:
                self.brokerList.SetSelection(0)
            self._setBrokerTooltip()

        finally:
            self.Enable(True)
            self.SetCursor(wx.Cursor(wx.CURSOR_DEFAULT))
            # self.spinner.Stop()


    def _setBrokerTooltip(self):
        """ Set the broker list tooltip to reflect the selected broker.
        """
        tt = ''
        broker = self.getSelectedName()
        if broker:
            info = self.brokers.get(broker)
            if info:
                tt = "{name}.{serviceType} ({host[0]} port {port})".format(**asdict(info))
        self.brokerInfo.SetLabel(tt)


    def setMessage(self, message: str, error=False):
        """ Set the message area text.

            :param message: Message text.
            :param error: If `True`, use the error font color and show
                message with a warning icon.
        """
        if error:
            color = self.textColorError
            message = f'⚠ {message}'
        else:
            color = self.textColorNormal

        self.errorText.SetForegroundColour(color)
        self.errorText.SetLabel(message)


    def startConnectThread(self, info: Dict[str, Any]):
        """ Kick off the `BrokerConnectThread` thread.
        """
        self.Enable(False)  # Doesn't look disabled; explicitly disable widgets?
        self.spinner.Start(timeout=30000)

        self.SetCursor(wx.Cursor(wx.CURSOR_WAIT))
        self.connectFailTimer.StartOnce(30000)
        self.thread = BrokerConnectThread(self, self.root, info,
                                          connectArgs=self.connectArgs,
                                          clientArgs=self.clientArgs)


    # =======================================================================
    #
    # =======================================================================

    def OnBrokerUpdate(self, evt):
        """ Handle a broker list update event.
        """
        self.setMessage('')
        current = self.getSelectedName()
        if current:
            self.defaultBroker = current
        self.setBrokers(evt.brokers)


    def OnConnectButton(self, _evt):
        """ Handle the 'Connect' button press.
        """
        self.setMessage('')
        info = None
        addr = None
        if self.brokerRB.GetValue():
            info = self.brokers.get(self.getSelectedName())
            # addr = '{host[0]}:{port}'.format(**info)
        else:
            addr = self.ipField.GetValue()

        if addr:
            try:
                # Test format and validity of the address (partially redundant
                # for advertised brokers, but relatively cheap to do)
                host, port = parseIP(addr, check=True)
                if self.ipRB.GetValue():
                    # Create broker info like `findBrokers()`
                    info = {'name': f'{addr}',
                            'serviceType': '_endaq._tcp.local.',
                            'host': [host],
                            'port': port,
                            'properties': {}}
                logger.debug(f'👍 Address valid: {host}:{port}')

            except ValueError as err:
                self.setMessage(str(err), error=True)
                return

        self.startConnectThread(info)


    def OnShow(self, evt):
        """ Handle dialog being shown/hidden.
        """
        if evt.IsShown():
            self.setBrokers(self.finder.getBrokerList())
            # self.spinner.Start(timeout=5000)
            self.finder.addCallback(self.brokerUpdateCallback)
        else:
            logger.debug('Stopping BrokerDialog timer, spinner, etc.')
            self.connectFailTimer.Stop()
            with suppress(KeyError):
                self.finder.removeCallback(self.brokerUpdateCallback)
            if self.ownFinder:
                self.finder.stop()
            self.spinner.Stop()
            if self.thread and self.thread.is_alive():
                logger.debug("BrokerDialog closing, but BrokerConnectThread still running!")


    def OnRadioButton(self, evt):
        """ Handle the broker selection type radio button changing.
        """
        self.setMessage('')
        but = evt.GetEventObject()
        self.enableGroup(0 if but == self.brokerRB else 1)


    def OnBrokerChoice(self, _evt):
        """ Handle a broker being selected from the list.
        """
        self._setBrokerTooltip()


    # =======================================================================
    #
    # =======================================================================

    def OnMQTTConnecting(self, _evt):
        """ Handle the start of an attempt to connect to a broker. Event
            posted by `BrokerConnectThread`.
        """
        self.setMessage('Connecting...')


    def OnBrokerSelected(self, evt):
        """ Handle (ostensibly) successful `MQTTConnector` creation. Event
            posted by `BrokerConnectThread`.
        """
        if self.root:
            wx.PostEvent(self.root, evt)
        self.EndModal(wx.ID_OK)


    def OnMQTTError(self, evt):
        """ Handle an MQTT-related error event.
        """
        self.connectFailTimer.Stop()
        self.Enable()
        self.connectBtn.Enable()
        self.spinner.Stop()
        self.SetCursor(wx.Cursor(wx.CURSOR_DEFAULT))

        self.setMessage(evt.message, error=True)


    def OnConnectFailTimer(self, _evt):
        """ Handle a contingency timeout event (i.e., the `BrokerConnectThread`
            failed in some unexpected way).
        """
        evt = events.EvtMQTTError("Timed out starting broker connection")
        wx.PostEvent(self, evt)


# ===========================================================================
#
# ===========================================================================

class BrokerNameDialog(BrokerDialog):
    """
    A simpler dialog for selecting an advertised broker name. It does not
    allow entering an IP. Selecting a broker not connect.
    """

    # noinspection PyUnresolvedReferences
    def initUI(self):
        outerpane = self.GetContentsPane()
        outerpane.SetSizerType('vertical')
        pane = sc.SizedPanel(outerpane, -1)
        pane.SetSizerType('form')
        pane.SetSizerProps(expand=True, proportion=1)

        self.brokerList = wx.ListBox(pane, -1,
                                     style=wx.LB_SINGLE | wx.LB_OWNERDRAW)
        self.brokerList.SetSizerProps(expand=True, proportion=1)
        self.brokerInfo = wx.StaticText(outerpane, -1, ' '*40)
        self.brokerInfo.SetSizerProps(expand=True, border=(['bottom', 'left'], 4), halign='center')
        self.brokerInfo.Enable(False)

        # Bottom buttons: Connect (OK) and Cancel
        buttonpane = sc.SizedPanel(outerpane, -1)
        buttonpane.SetSizerType("horizontal")
        buttonpane.SetSizerProps(expand=True)
        sc.SizedPanel(buttonpane, -1).SetSizerProps(proportion=1)  # Spacer
        self.spinner = Spinner(buttonpane, timeout=1000)
        self.spinner.SetSizerProps(border=(['top', 'right'], 4))
        self.connectBtn = wx.Button(buttonpane, wx.ID_OK)
        self.connectBtn.SetSizerProps(halign="right")
        wx.Button(buttonpane, wx.ID_CANCEL).SetSizerProps(halign="right")

        self.Bind(wx.EVT_SHOW, self.OnShow)
        self.Bind(wx.EVT_CHOICE, self.OnBrokerChoice)
        self.Bind(events.EVT_BROKER_UPDATE, self.OnBrokerUpdate)


    def setMessage(self, message: str, error=False):
        pass


    def OnShow(self, evt):
        """ Handle dialog being shown/hidden.
        """
        if evt.IsShown():
            self.setBrokers(self.finder.getBrokerList())
            self.spinner.Start(timeout=5000)
            self.finder.addCallback(self.brokerUpdateCallback)
        else:
            with suppress(KeyError):
                self.finder.removeCallback(self.brokerUpdateCallback)
            if self.ownFinder:
                self.finder.stop()
            self.spinner.Stop()


# ===========================================================================
# DIALOG TEST CODE. REMOVE LATER.
# ===========================================================================

if __name__ == '__main__':
    logger.setLevel(logging.DEBUG)
    app = wx.App()
    kind = BrokerNameDialog(None)
    # kind = BrokerDialog(None)
    with kind as dlg:
        q = dlg.ShowModal()
        if q == wx.ID_OK:
            print(f'Selected {dlg.getSelectedName()!r}')
        elif q == wx.ID_CANCEL:
            print('cancelled')
