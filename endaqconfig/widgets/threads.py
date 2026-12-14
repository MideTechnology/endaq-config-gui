"""
Threads used by the Device Dialog, for display updating and sending
simple commands to devices in the background.
"""

from functools import partial
import logging
import socket
import threading
from time import sleep, time
import weakref
from typing import Any, Callable, Dict, List, Optional, Tuple, Union, TYPE_CHECKING

from endaq.device import (Recorder, getDevices, DeviceError, CommandError,
                          CommunicationError, DeviceTimeout, UnsupportedFeature)
from endaq.device.command_interfaces import SerialCommandInterface
from endaq.device.config import RemoteConfigInterface
from endaq.device.https_interface import HTTPSCommandInterface
import endaq.device.https_interface as https
from endaq.device.mqtt.discovery import MDNSInfo, MDNSFinder, fullServiceName
from endaq.device.mqtt.mqtt_interface import MQTTConnector, MQTTCommandInterface
from endaq.device.response_codes import (DeviceStatusCode, CommandResponseCode,
                                         WiFiConnectionStatus)

import wx

from endaqconfig.common import isOnline, isSleeping
from endaqconfig.widgets.events import (EvtMQTTConnecting, EvtMQTTConnected,
                                        EvtMQTTDisconnected, EvtMQTTError,
                                        EvtBrokerSelected, EvtConfigWiFiConnectionCheck,
                                        EvtClosingTemp, EvtConfigWiFiScan,
                                        EvtThreadComplete, EvtThreadsComplete)

# from .debug_lock import DebugRLock

# noinspection PyUnusedImports
if TYPE_CHECKING:
    from .device_dialog import DeviceSelectionDialog
    from .broker_dialog import BrokerDialog
    from endaqconfig.wifi_tab import WiFiSelectionTab


logger = logging.getLogger(__name__)


# ===========================================================================
#
# ===========================================================================

class DeviceScanThread(threading.Thread):
    """
    Thread that collects devices, connected via USB (MSD and serial) and
    MQTT.
    """

    # For debugging, to make it clear in the log if a thread is new
    _INDEX = 0

    def __init__(self,
                 parent: "DeviceSelectionDialog",
                 interval: float = 3):
        """
        Thread that collects devices, connected via USB and MQTT.

        :param parent: The parent dialog.
        :param interval: Time (seconds) between scans for devices. 0 or
            `None` will run once.
        """
        self.parent = parent
        self.interval = interval

        self.paused = threading.Event()  # Set to pause the scanning
        self.stop = threading.Event()  # Set to kill the thread
        self.mqttUpdated = threading.Event()  # Set when the set of MQTT devices changes
        self.updateThreads: Dict[Recorder, "DeviceCommandThread"] = {}
        self.updateCancelled = threading.Event()
        self.updating = threading.RLock()

        self.lastScan: float = 0.0
        self.lastMqttGet: float = 0.0  # last time parent.connector.getDevices() called
        self.mqttDevices = set()  # Last found MQTT devices
        self.lastMqttSerials = set()  # Serial numbers of known MQTT devices
        self.devices = set()  # All found devices, USB and MQTT
        self.forgotten: List[weakref.ref] = []  # Removed instances, excluded from scan results

        DeviceScanThread._INDEX += 1
        super().__init__(name=f'{type(self).__name__}-{DeviceScanThread._INDEX}',
                         daemon=True)

        self.mqttUpdated.set()
        # logger.debug(f'Created {self.name}')


    def clearCache(self):
        """ Clear cached recorders and related data.
        """
        with self.updating:
            self.mqttDevices.clear()
            self.lastMqttSerials.clear()
            self.devices.clear()


    def forgetDevice(self, device: Recorder):
        """ Remove a `Recorder` instance, so that a new instance of the
            device is created by the next scan. The next scan happens
            immediately, rather than waiting for the scan interval.

            Note: removal is by identity; a new instance of the same device
            compares equal to the old one.
        """
        with self.updating:
            self.forgotten.append(weakref.ref(device))
            self.devices = {d for d in self.devices if d is not device}
            self.mqttDevices = {d for d in self.mqttDevices if d is not device}
            self.updateThreads = {d: t for d, t in self.updateThreads.items()
                                  if d is not device}
            self.lastScan = 0
            self.mqttUpdated.set()


    def isForgotten(self, device: Recorder) -> bool:
        """ Is the given `Recorder` instance one removed by `forgetDevice()`?
        """
        return any(ref() is device for ref in self.forgotten)


    def onUpdate(self, update: dict):
        """
        Called by the `MQTTConnector` when an update arrives. The parent
        must supply this to `MQTTConnector` during its instantiation (via
        the `updateCallback` argument).

        :param update: A dictionary of data, the ``EBMLResponse`` content of
            a `MQTTDeviceManager` state update message.
        """
        try:
            # print(update.get('DeviceList'))
            sns = set(d.get('SerialNumber') for d in update['DeviceList']['DeviceListItem'])
            if sns != self.lastMqttSerials:
                logger.debug('Got update from Manager; devices changed')
                self.lastMqttSerials = sns
                self.mqttUpdated.set()
            elif set(d.serialInt for d in self.parent.recorders).difference(sns):
                # XXX: Occasionally reported devices unchanged but some not shown... not sure why, so here's a hack
                logger.debug('Got update from Manager; same devices, but some not displayed?')
                self.lastMqttSerials = sns
                self.mqttUpdated.set()
            else:
                logger.debug('Got update from Manager; same devices')
        except KeyError:
            pass


    def stopped(self):
        """ Has the thread either stopped or in the process of stopping?
        """
        return not self.is_alive() or self.stop.is_set() or self.parent.isDead()


    def isBusy(self, dev: Recorder) -> bool:
        """ Is the device in use by the parent dialog (i.e., has an open
            configuration window or a running command thread)? Busy
            devices are not polled for status.
        """
        try:
            isBusy = getattr(self.parent, 'isBusy', None)
            return bool(isBusy and isBusy(dev))
        except RuntimeError:
            # Dict changed during check (from the GUI thread); err on the
            # side of caution and skip it this time around.
            return True


    def scan(self):
        """ Collect found devices.
        """
        self.lastScan = now = time()
        devices = set()

        # logger.debug('Collecting USB devices...')
        localdevs = getDevices()
        for d in localdevs:
            if isinstance(d.command, MQTTCommandInterface):
                d.command.getStatus()
                with d.command._synchronized_lock, d._synchronized_lock:
                    if isinstance(d.config, RemoteConfigInterface):
                        d.config.device = None
                        d.config = None
                    d.command.close()
                    d.command.device = None
                    d.command = None
        devices.update(localdevs)

        if self.parent.https:
            # logger.debug('Collecting HTTPS devices...')
            httpsdevs = https.getDevices(finder=self.parent.finder)
            devices.update(httpsdevs)

        connected = self.parent.connector and self.parent.connector.client.is_connected()

        if connected and (self.mqttUpdated.is_set() or now - self.lastMqttGet > 30):
            # logger.debug('Collecting MQTT devices...')
            try:
                self.parent.connector.exclude = {d.serialInt for d in localdevs}
                mqttDevices = set(self.parent.connector.getDevices(offline=True,
                                                                   managerTimeout=300,
                                                                   callback=self.stopped))
                with self.updating:
                    self.mqttDevices = mqttDevices
                    self.lastMqttGet = now
            except TimeoutError:
                logger.debug('timed out getting MQTT devices')

            logger.debug('Got MQTT devices.')

        self.mqttUpdated.clear()
        devices.update(self.mqttDevices)

        with self.updating:
            # Exclude removed instances, in case this scan started before
            # they were removed (and drop references to deleted ones).
            self.forgotten = [ref for ref in self.forgotten if ref() is not None]
            if self.forgotten:
                devices = {d for d in devices if not self.isForgotten(d)}
                self.mqttDevices = {d for d in self.mqttDevices if not self.isForgotten(d)}

            currentThreads = {}

            # Check if any previous update threads failed and collect any
            # that are still running (although they should all be done by now,
            # either successfully or had the command time out)
            for dev, thread in self.updateThreads.items():
                if thread.failed.is_set():
                    logger.debug(f'Update thread for {dev} failed: {thread.failure!r}')
                elif dev in devices and thread.is_alive():
                    currentThreads[dev] = thread

            self.devices = devices

        # print(devices)
        with self.updating:
            # logger.debug('Starting updateDeviceStatus threads')
            for dev in self.devices.copy():
                if not dev.hasCommandInterface:
                    continue
                if self.isBusy(dev):
                    # Device has a config window open or a command running
                    continue
                # if dev.command.status[0] == 0:  # device has reported status
                #     continue
                if isSleeping(dev):
                    # print(f'{dev} sleeping, skip')
                    continue
                if (not isOnline(dev) and dev.command.status[1] is not None and not dev.command.available):
                    # Note: non-MQTT devices can't report status w/o command, so also
                    # check if the command interface is available.
                    # print(f'{dev} offline, skip')
                    continue

                if dev not in self.updateThreads:
                    currentThreads[dev] = DeviceCommandThread(self.parent,
                                                              dev, updateDeviceStatus,
                                                              args=(dev,),
                                                              kwargs={'callback': self.stopped})

            self.updateThreads = currentThreads


    def run(self):
        """ Main loop.
        """
        logger.debug(f'Starting main loop of {self.name}')
        while not self.stop.is_set():
            if self.paused.is_set():
                sleep(0.1)
                continue

            # noinspection broad-exception
            try:
                now = time()
                if (not self.interval
                        or now - self.lastScan > self.interval
                        or self.mqttUpdated.is_set()):
                    self.scan()

                if not self.interval:
                    # One-off scan
                    break

            except Exception:
                logger.exception('Error in DeviceScanThread loop, continuing')

            sleep(1)
        logger.debug(f'Exiting main loop of {self.name}')


    def getDevices(self) -> List[Recorder]:
        """ Get a list of all active devices.
        """
        devs = self.devices.copy()
        return sorted(devs, key=lambda x: x.serialInt)


    def getDeviceStatuses(self):
        return {dev: getDeviceStatus(dev) for dev in self.devices.copy()}


# ===========================================================================
#
# ===========================================================================

class DeviceCommandThread(threading.Thread):
    """
    A slightly safer-than-normal thread for asynchronously calling simple
    `Recorder` methods. Exceptions are caught and kept for later handing.

    Note: Threads start immediately upon instantiation!
    """

    def __init__(self,
                 parent: Optional[wx.Window],
                 device: Recorder,
                 command: Callable,
                 args=None,
                 kwargs=None,
                 what: Optional[str] = None,
                 dialog: bool = False,
                 ignore: Optional[type] = None,
                 successCallback: Optional[Callable] = None,
                 failureCallback: Optional[Callable] = None):
        """ A slightly safer-than-normal thread for asynchronously calling
            simple `Recorder` methods. Note that threads start immediately
            upon instantiation!

            :param parent: The parent window/dialog from which the thread was
                started.
            :param device: The device running the command.
            :param command: The function/method to call.
            :param args: A tuple/list of positional arguments for the command.
            :param kwargs: A dict of keyword arguments for the command.
            :param what: A human-readable description of the command.
            :param dialog: `True` if the parent should show a dialog if
                the command failed.
            :param ignore: An exception type that the `OnThreadComplete`
                event handler should ignore instead of showing a dialog.
            :param successCallback: A callback function executed upon success.
                It must take one or more `DeviceCommandThread` instances.
            :param failureCallback: A callback function executed upon failure.
                It must take one or more `DeviceCommandThread` instances.
        """
        self.parent = parent
        self.device = device
        self.command = command
        self.args: Tuple[Any] = args or tuple()
        self.kwargs: Dict[str, Any] = kwargs or dict()
        self.dialog = dialog
        self.ignore = ignore
        self.what = what if what is not None else f"executing '{command.__name__}'"
        self.successCallback = successCallback
        self.failureCallback = failureCallback

        self.completed = threading.Event()  # Set upon successful completion
        self.result: Any = None  # The result of the function (if any)
        self.failed = threading.Event()  # Set if command raises an exception
        self.failure: Optional[Exception] = None  # Exception raised by the command (if any)

        super().__init__(daemon=True)
        self.name = self.name.replace('Thread',
                                      f'{type(self).__name__}_{device.serial} ({command.__name__})')

        if hasattr(self.parent, 'threads'):
            self.parent.threads[self.device] = self

        self.start()


    def run(self):
        try:
            self.result = self.command(*self.args, **self.kwargs)
            self.completed.set()
            # logger.debug(f'{self.name}: {self.device} '
            #              f'{self.command.__name__} succeeded')
        except Exception as err:
            self.failure = err
            self.failed.set()
            logger.error(f'{self.name}: {self.device} '
                         f'{self.command.__name__} failed: {err!r}')

        if self.parent:
            wx.PostEvent(self.parent, EvtThreadComplete(thread=self))


# ===========================================================================
#
# ===========================================================================

def updateDeviceStatus(device: Recorder, callback: Callable, timeout=1):
    """ Get updated status and battery info (if available) from the device
        via serial (filesystem-based devices don't report status, MQTT
        devices automatically update themselves).

        This is intended to be run in its own thread for asynchronicity.
    """
    if not device.hasCommandInterface:
        # Very old firmware and/or no serial command interface.
        return

    if type(device.command) in (SerialCommandInterface, HTTPSCommandInterface):
        # print(f'Updating status of {device}')
        try:
            if device.firmwareVersion >= 10000:
                try:
                    device.command.getBatteryStatus(timeout=timeout, callback=callback)
                except CommunicationError as err:
                    logger.debug(f'getBatteryStatus to {device} failed: {err!r}')
                    pass
                except CommandError:
                    # Older FW that doesn't support GetBatteryStatus returns
                    # ERR_INVALID_COMMAND. Try to `ping` to get status.
                    try:
                        device.command.ping(timeout=timeout, callback=callback)
                    except (DeviceError, AttributeError, IOError) as err:
                        logger.debug(f'Ping to {device} failed: {err!r}')
                        pass
            else:
                device.command.ping(timeout=timeout, callback=callback)

        except (DeviceError, AttributeError, IOError) as err:
            logger.debug(f'Ping to {device} failed: {err!r}')
            pass
        except (NotImplementedError, UnsupportedFeature):
            pass
        except TimeoutError:
            logger.debug(f'updateDeviceStatus(): Timed out updating {device}')
            pass

    try:
        # This will read and cache the calibration data.
        # XXX: What if the userpage is updated?
        if device.canRecord and device.command.status[1] in (DeviceStatusCode.IDLE, DeviceStatusCode.IDLE_UNMOUNTED):
            device.getCalExpiration()
    except (DeviceError, AttributeError, IOError, TimeoutError):
        pass


def getDeviceStatus(device: Recorder) \
        -> Tuple[Optional[Tuple],
                 Tuple[Optional[int], str],
                 Optional[str],
                 Optional[int],
                 bool]:
    """ Get the device's cached battery info, status, lock ID, and command
        interface availability in a form that can be hashed and easily tested
        for changes. Note that this only uses the current/last reported
        status; it does not ping the device to update it.

        :return: A tuple containing the device's battery status, status code
            and message, path, lock ID, and whether it has read calibration
            data yet.
    """
    if not device.hasCommandInterface:
        # Old devices won't have a CommandInterface.
        return (None, (DeviceStatusCode.IDLE, ''), None, None, True)

    # All command interfaces have _battery, status, and lockId, but only
    # newer serial and MQTT interfaces set them. Older devices will set
    # status, but it will be the same as the command response.
    cmd = device.command
    bat = cmd._battery[1]
    if isinstance(bat, dict):
        bat = tuple(bat.values())
    return (bat, cmd.status[1:], device.path, cmd.lockId[1],
            bool(device._calibration))


# ===========================================================================
#
# ===========================================================================

class BrokerConnectThread(threading.Thread):
    """
    Mechanism to connect to a broker. Auto-starts on instantiation. Stops
    after posting an event.

    Posts events to its 'parent' (usually a `BrokerDialog`, but will be the
    root `DeviceSelectionDialog` when it opens with "Show remote devices"
    checked).
    """

    def __init__(self,
                 parent: Union["DeviceSelectionDialog", "BrokerDialog"],
                 root: Union["DeviceSelectionDialog", "BrokerDialog"],
                 brokerInfo: Dict[str, Any],
                 findTimeout: float = 2.5,
                 **connectorArgs,
                 ):
        """ Mechanism to connect to a broker. Auto-starts on instantiation.
            Keyword arguments not listed below are passed to the
            instantiation of the `MQTTConnector`.

            :param parent: The parent dialog (a `BrokerDialog` or
                `DeviceSelectionDialog`).
            :param root: The 'root' `DeviceSelectionDialog`. Can be the same
                as `parent` if thread started by it.
            :param brokerInfo: The info about the selected broker (e.g., from
                `endaq.device.mqtt.discovery.findBrokers()`).
        """
        self.parent = parent
        self.root = root
        self.info = brokerInfo
        self.findTimeout = findTimeout
        self.connectorArgs = dict(connectorArgs)
        self.stop = threading.Event()  # Set to kill the thread

        super().__init__(daemon=True)
        self.name = f'BrokerConnect{self.name}'

        self.start()


    def getBrokerInfo(self, name: str) -> MDNSInfo:
        """ Find the mDNS info for a broker name.
        """
        finder: MDNSFinder = getattr(self.root, 'finder', None)

        # noinspection non-overlapping-comparison
        if finder is not None:
            fullname = fullServiceName(name)
            deadline = time() + self.findTimeout
            while time() < deadline:
                if info := finder.getBrokerDict().get(fullname, None):
                    return info
                sleep(0.5)
        return None


    def run(self):
        self.postEvent(EvtMQTTConnecting(info=self.info))
        if not isinstance(self.info, MDNSInfo):
            t0 = time()
            self.info = self.getBrokerInfo(self.info)
            logger.debug(f'found default broker in {time() - t0:.4f} seconds')
        if not isinstance(self.info, MDNSInfo):
            self.postError('Could not find broker', None)
            return
        onConnect = partial(postCallbackEvent, EvtMQTTConnected, self.root)
        onDisconnect = partial(postCallbackEvent, EvtMQTTDisconnected, self.root)

        # noinspection unresolved-references
        onConnect.__name__ = 'EvtMQTTConnected'
        # noinspection unresolved-references
        onDisconnect.__name__ = 'EvtMQTTDisconnected'

        kwargs = self.connectorArgs
        kwargs.update(self.info)
        kwargs['connectCallback'] = onConnect
        kwargs['disconnectCallback'] = onDisconnect

        try:
            con = MQTTConnector(**kwargs)

        except TimeoutError as err:
            self.postError('Timeout connecting to broker', err)
            return
        except CommunicationError as err:
            self.postError('Could not connect to broker', err)
            return
        except Exception as err:
            self.postError(str(err), err)
            return

        # Connected to the broker; check the `MQTTDeviceManager`
        try:
            con.command.ping()
            self.postEvent(EvtBrokerSelected(connector=con, info=self.info))

        except (CommunicationError, TimeoutError) as err:
            self.postError("Could not contact enDAQ Device Manager", err)

        except socket.gaierror as err:
            self.postError(f"Could not resolve hostname", err)

        except ConnectionRefusedError as err:
            self.postError("Connection refused", err)

        except Exception as err:
            self.postError(str(err), err)


    def postEvent(self, evt: wx.Event):
        """ Post an event to the parent, if it still exists (the parent
            dialog may be closed while the thread runs).
        """
        try:
            wx.PostEvent(self.parent, evt)
        except RuntimeError as e:
            # Possibly called while changing windows or cleaning up,
            # which is (probably) okay.
            logger.debug(f'Ignoring failure posting to {self.parent}: {e}')


    def postError(self, message: str, err: Exception):
        """ Post an `EVT_MQTT_ERROR` event.
        """
        self.postEvent(EvtMQTTError(message=message, exception=err))


def postCallbackEvent(eventType: type[wx.Event],
                      target: Union["DeviceSelectionDialog", "BrokerDialog"],
                      *args):
    """ Post an event in response to an MQTT connect or disconnect callback.
        Meant to be set as `MQTTConnector.onConnect` or `MQTTConnector.onDisconnect`
        after using `partial` to set the `eventType` and `target`. Other
        arguments (the MQTT client callback arguments) are sent in the
        posted event.

        :param eventType: The MQTT event class to post (e.g.,
            `events.EvtMQTTConnected` or `events.EvtMQTTDisconnected`)
        :param target: The dialog to which to post the event.
    """
    if not target:
        # Can happen in testing, shouldn't happen elsewhere
        logger.debug('postCallbackEvent: No target specified!')
        return
    try:
        # noinspection PyArgumentList
        wx.PostEvent(target, eventType(args=args))
    except RuntimeError as evt:
        # Possibly called while changing windows or cleaning up,
        # which is (probably) okay.
        logger.debug(f'Ignoring failure posting {eventType.__name__} to {target}: {evt}')
        pass


# ===============================================================================
#
# ===============================================================================

class StatusCheckThread(threading.Thread):
    """ Thread for continually checking the current status of the network
        connection, done asynchronously. Used by `WiFiSelectionTab`.
    """

    def __init__(self, parent: 'WiFiSelectionTab',
                 interval: float = 4,
                 timeout: float = 20,
                 extra: bool = False):
        """ Thread for continually checking the current status of the network
            connection, done asynchronously.

            :param parent: The parent `WifiSelectionTab`
            :param interval: Time (in seconds) between each check of the
                network status
            :param timeout: Time (in seconds) to wait for the device to
                finish checking the network status
            :param extra: If `True`, include additional information in the
                update event.
        """
        super(StatusCheckThread, self).__init__(name=type(self).__name__)
        self.daemon = True

        self.parent = parent
        self.interval = interval
        self.timeout = timeout
        self.extra = extra
        self.cancel = threading.Event()
        self.cancel.clear()


    def run(self):
        """ The main loop.
        """
        sleep(self.interval)

        timeout = self.timeout
        device = self.parent.device
        extra = self.parent.parent.showAdvanced

        while bool(self.parent) and not self.cancel.is_set():
            result = {}

            # if self.parent.working.is_set():
            if self.parent.scanThread.is_alive():
                sleep(self.interval)
                continue

            try:
                result.update(device.command.queryWifi(timeout=timeout))

                if extra and not result.get('WiFiConnectionStatus', 0) & WiFiConnectionStatus.CHANGING:
                    try:
                        mac, ip = device.command.getNetworkAddress(timeout=timeout)
                        result['MACAddress'] = mac
                        result['IPV4Address'] = ip
                    except CommandError as err:
                        if err.errno != CommandResponseCode.ERR_BUSY:
                            raise

            except DeviceTimeout:
                logger.warning("Timed out when checking the network connection, retrying")
                continue

            except DeviceError as E:
                if E.args and E.args[0] == DeviceStatusCode.ERR_BUSY:
                    logger.info("Device reported ERR_BUSY, retrying")
                    sleep(1)
                    continue
                else:
                    logger.error(E)
                    raise

            try:
                if result:
                    evt = EvtConfigWiFiConnectionCheck(result=result)
                    if bool(self.parent):
                        wx.PostEvent(self.parent, evt)
                sleep(self.interval)

            except IOError as E:
                logger.warning(E)
                # XXX: What is this?
                evt = EvtClosingTemp()  # wx.CloseEvent(id=-1)
                if bool(self.parent):
                    wx.PostEvent(self.parent, evt)

                break

        logger.debug(f'Exiting main loop of {self.name}')


# ===============================================================================
#
# ===============================================================================

class WiFiScanThread(threading.Thread):
    """ Thread for asynchronously retrieving a list of Wi-Fi APs from the
        wireless-enabled device. Posts an `EVT_CONFIG_WIFI_SCAN` event when
        complete. Can be cancelled by calling `cancel.set()`. Used by
        `WiFiSelectionTab`.
    """

    def __init__(self,
                 parent: "WiFiSelectionTab",
                 interval: float = .25,
                 timeout: int = 30,
                 pause: int = 0):
        """ Thread for asynchronously retrieving a list of Wi-Fi APs from the
            wireless-enabled device. Posts an `EVT_CONFIG_WIFI_SCAN` event when
            complete. Can be cancelled by calling `cancel.set()`.

            :param parent: The parent `WifiSelectionTab`
            :keyword interval: Time (in seconds) between reads of the device's
                RESPONSE file.
            :keyword timeout: Time (in seconds) to wait for the device to
                complete a Wi-Fi scan.
            :keyword pause: A time (in seconds) to delay before the scan.
        """
        super(WiFiScanThread, self).__init__(name=type(self).__name__)
        self.daemon = True

        self.parent = parent
        self.interval = interval
        self.timeout = timeout
        self.pause = pause
        self.cancel = threading.Event()
        self.cancel.clear()


    def run(self):
        """ The scanning thread's main loop.
        """
        data = None
        E = None

        sleep(self.pause)

        try:
            data = self.parent.device.command.scanWifi(timeout=self.timeout,
                                                       interval=self.interval,
                                                       callback=self.cancel.is_set)
        except Exception as err:
            E = err
            logger.error(f'Error in Wi-Fi scan: {err!r}', stack_info=True)

        evt = EvtConfigWiFiScan(data=data, error=E)

        try:
            wx.PostEvent(self.parent, evt)
        except RuntimeError:
            # Dialog probably closed during scan, which is okay.
            pass


# ===============================================================================
#
# ===============================================================================

class ThreadWatcher(threading.Thread):
    """
    A thread that calls a function after all given threads stop.
    """

    def __init__(self,
                 parent: "DeviceSelectionDialog",
                 threads: List[DeviceCommandThread],
                 what: str = 'executing a command',
                 timeout: float = 10.0,
                 dialog: bool = True,
                 ignore: Optional[type] = None,
                 successCallback: Optional[Callable] = None,
                 failureCallback: Optional[Callable] = None):
        """
        :param parent: The parent `DeviceSelectionDialog`.
        :param threads: A list of `threading.Thread` objects (e.g. created in
            `DeviceSelectionDialog.startThreads()`)
        :param successCallback: A callback function executed upon successes.
            It must take one or more `DeviceCommandThread` instances.
        :param failureCallback: A callback function executed upon failures.
            It must take one or more `DeviceCommandThread` instances.
        """
        self.parent = parent
        self.threads = threads
        self.what = what
        self.timeout = timeout
        self.dialog = dialog
        self.ignore = ignore
        self.successCallback = successCallback
        self.failureCallback = failureCallback

        super().__init__(daemon=True)
        self.name = self.name.replace('Thread', 'ThreadWatcher')


    def __str__(self):
        living = sum(1 for t in self.threads if t.is_alive())
        return f'{self.name} {self.what!r} ({living}/{len(self.threads)} live threads)'


    def __repr__(self):
        return f'<{type(self).__name__}({self})>'


    def run(self):
        deadline = time() + self.timeout
        while time() < deadline:
            if self.parent.isDead():
                return

            if not any(t.is_alive() for t in self.threads):
                break

            sleep(0.25)

        if self.parent:
            wx.PostEvent(self.parent, EvtThreadsComplete(watcher=self))


def makeThreadErrorMessage(t: DeviceCommandThread) -> str:
    """ Format an error message for a failed device command. Also writes
        a message to the log.
    """
    device = t.device
    commandName = t.command.__name__

    if t.is_alive() or isinstance(t.failure, TimeoutError):
        logger.error(f'{commandName} timed out on {device}')
        cause = "(timed out)"

    elif t.failed.is_set():
        logger.error(f'{commandName} failed on {device}: {t.failure!r}')
        cause = "(error)"

    else:
        logger.error(f"{device} in unknown state after {commandName} (shouldn't happen!)")
        cause = '(unknown)'

    return f"{t.device.productName} SN:{t.device.serial} {cause}"
