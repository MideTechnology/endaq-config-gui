"""
New, modular configuration system. Dynamically creates the UI based on the new
"UI Hints" data. The UI is described in EBML; UI widget classes have the same
names as the elements. The crucial details of the widget type are also encoded
into the EBML ID; if there is not a specialized subclass for a particular
element, this is used to find a generic widget for the data type.

Basic theory of operation:

* Configuration items with values of `None` do not get written to the config
    file.
* Fields with checkboxes have a value of `None` if unchecked.
* Disabled fields also have a value of `None`.
* Children of disabled fields have a value of `None`, as do children of fields
    with checkboxes (i.e. `CheckGroup`) if their parent is unchecked.
* The default value for a field is in the native units/data type as in the
    config file. Setting a field to the default uses the same mechanism as
    setting it according to the config file.
* Fields with values that aren't in the config file get the default; if they
    have checkboxes, the checkbox is left unchecked.

:todo: Clean up (maybe replace) the old calibration and info tabs.
:todo: There are some redundant calls to update enabled and checkbox states.
    They don't cause a problem, but they should be cleaned up.
"""

import errno
import logging
import os
import weakref
from contextlib import suppress
from typing import Any, Callable, Dict, Optional, Union

import wx
import wx.lib.sized_controls as SC

from ebmlite import loadSchema
import endaq.device
from endaq.device import (Recorder, configio, ConfigError, CommunicationError,
                          CommandError, UnsupportedFeature)
from endaq.device.response_codes import DeviceStatusCode
from endaq.device.mqtt.mqtt_interface import MQTTCommandInterface
import endaq.device.mqtt.discovery

from endaqconfig import base
from endaqconfig.common import isCompiled, isGateway, isWifi
from endaqconfig.widgets import icons
from endaqconfig.widgets.shared import showError
from endaqconfig.widgets.threads import DeviceCommandThread

# Widgets. Even though some of these modules aren't used directly, they need
# to be imported so that their contents can get into the `base.TAB_TYPES` and
# `base.FIELD_TYPES` dictionaries.
from endaqconfig import special_tabs
from endaqconfig import wifi_tab

# noinspection unused-imports
from endaqconfig import command_buttons, special_fields

# ===============================================================================
#
# ===============================================================================

__DEBUG__ = False

logger = logging.getLogger(__name__)

# ===============================================================================
#
# ===============================================================================


class ConfigDialog(SC.SizedDialog):
    """ Root window for recorder configuration.
    """
    # Used by the Info tab. Remove after refactoring the legacy tabs.
    ICON_INFO = 0
    ICON_WARN = 1
    ICON_ERROR = 2

    EXPORT_TOOLTIPS = (
        None,  # No Wi-Fi or cal
        "Does not include user calibration.",
        "Does not include Wi-Fi AP configuration.",
        "Does not include calibration or Wi-Fi AP configuration."
    )


    PING_INTERVAL = 2000  # 'keep alive' ping interval (ms)


    # XXX: REMOVE NEXT LINE LATER
    # noinspection unresolved-references
    def __init__(self, *args, **kwargs):
        """ Constructor. Takes standard `SizedDialog` arguments, plus:

            :param device: The recorder to configure (an instance of a
                `endaq.device.Recorder` subclass)
            :param setTime: If `True`, the 'Set device clock on exit'
                checkbox will be checked by default.
            :param saveOnOk: If `False`, exiting the dialog with OK will not
                save to the recorder. Primarily for debugging.
            :param useUtc: If `True`, the 'in UTC' checkbox for wake times
                will be checked by default.
            :param showAdvanced: If `True`, show configuration options flagged
                as 'advanced.'
            :param wifi: If `False`, hide configuration options relevant to
                Wi-Fi. Default is `True` (show Wi-Fi widgets, if present
                in the `CONFIG.UI`).
            :param onClose: A function called when a nonmodal dialog closes,
                taking the dialog and the result (the same as returned by
                `configureRecorder()`, `None` if cancelled) as arguments.
            :keyword prefs: A dict-like object of retained settings.
                Items with keys that duplicate the keyword arguments listed
                above will be used as defaults.
        """
        self.schema = loadSchema('mide_config_ui.xml')
        self.device: Recorder = kwargs.pop('device', None)
        self.showWifi: bool = kwargs.pop('wifi', True)
        self.DEBUG: bool = kwargs.pop('debug', __DEBUG__)
        icon = kwargs.pop('icon', None)
        self.onClose: Optional[Callable] = kwargs.pop('onClose', None)
        self._finished = False  # Set when a nonmodal dialog has closed

        self.prefs = kwargs.pop('prefs', {})
        _kwargs = dict(self.prefs)
        _kwargs.update(kwargs)

        self.setTime: bool = _kwargs.pop('setTime', True)
        self.saveOnOk: bool = _kwargs.pop('saveOnOk', True)
        self.useUtc: bool = _kwargs.pop('useUtc', True)  # Modified by child widgets
        self.showAdvanced: bool = _kwargs.pop('showAdvanced', False)

        self.postConfigMessage = None

        if not self.showWifi:
            self.excludeIds = [0x18ff7f]
        else:
            self.excludeIds = []

        if self.DEBUG:
            # May be redundant when running standalone, but just in case:
            logger.setLevel(logging.DEBUG)

        try:
            devName = self.device.productName
            if self.device.path:
                devName += (" (%s)" % self.device.path)
        except AttributeError:
            # Typically, this won't happen outside of testing.
            devName = "Recorder"

        try:
            # HACK: Force the config interface to load data. This really
            # shouldn't be necessary, but this is a bit of a special case.
            # This will probably get fixed in `endaq.device`.
            self.device.config.configUi = None
            _ = self.device.config.items
        except AttributeError as err:
            # Typically, this won't happen outside of testing, either.
            logger.debug(f'AttributeError forcing config to load: {err}')

        frameKwargs = {k: v for k, v in kwargs.items()
                       if k in ('id', 'title', 'pos', 'size', 'style', 'name')}
        frameKwargs.setdefault("title", f"Configure {devName}")
        frameKwargs.setdefault("style", wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        super(ConfigDialog, self).__init__(*args, **frameKwargs)

        icon = icons.icon.GetIcon() if icon is None else icon
        if icon:
            self.SetIcon(icon)

        pane = self.GetContentsPane()
        self.notebook = wx.Notebook(pane, -1)
        self.notebook.SetSizerProps(expand=True, proportion=-1)

        self.configData = {}
        self.origConfigData = {}
        self.unknownConfigData = {}  # config.cfg items not in CONFIG.UI

        self.configItems = {}
        self.configValues = base.ConfigContainer(self)
        self.displayValues = base.DisplayContainer(self)

        # Variables to be accessible by field expressions. Includes mapping
        # None to ``null``, making the expressions less specific to Python.
        self.expressionVariables = {'Config': self.displayValues,
                                    'null': None}

        self.tabs = []

        self.wifiTab = None
        self.hasCal = False

        self.hints = self.device.config.getConfigUI()
        self.buildUI()
        self.loadConfigData()

        self.pingTimer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.OnPingTimer, self.pingTimer)

        # check_box_sizer = wx.BoxSizer(wx.HORIZONTAL)
        check_box_sizer = SC.SizedPanel(pane, -1)
        check_box_sizer.SetSizerType("horizontal")
        check_box_sizer.SetSizerProps(expand=True)

        self.setClockCheck = wx.CheckBox(check_box_sizer, -1, "Set device clock on exit")
        self.setClockCheck.SetSizerProps(expand=True, border=(['top', 'bottom'], 8))

        SC.SizedPanel(check_box_sizer, -1).SetSizerProps(proportion=1)  # Spacer

        if self.device.hasWifi and self.showWifi:
            self.applyWifiChangesCheck = wx.CheckBox(check_box_sizer, -1, "Apply Wi-Fi changes on exit")
            self.applyWifiChangesCheck.SetSizerProps(halign='right', expand=True,
                                                     border=(['top', 'bottom'], 8))
            # self.applyWifiChangesCheck.SetValue(True)
        else:
            self.applyWifiChangesCheck = None

        buttonpane = SC.SizedPanel(pane, -1)
        buttonpane.SetSizerType("horizontal")
        buttonpane.SetSizerProps(expand=True)  # , border=(['top'], 8))

        self.importBtn = wx.Button(buttonpane, -1, "Import...")
        self.exportBtn = wx.Button(buttonpane, -1, "Export...")

        exportTT = "Export device configuration data."
        importTT = "Import device configuration data."

        x = (0b10 if self.wifiTab is not None else 0) | self.hasCal
        if x:
            exportTT = f"{exportTT}\n{self.EXPORT_TOOLTIPS[x]}"
            importTT = f"{importTT}\n{self.EXPORT_TOOLTIPS[x]}"

        self.exportBtn.SetToolTip(exportTT)
        self.importBtn.SetToolTip(importTT)

        SC.SizedPanel(buttonpane, -1).SetSizerProps(proportion=1)  # Spacer
        wx.Button(buttonpane, wx.ID_OK, "Save")
        wx.Button(buttonpane, wx.ID_CANCEL)
        buttonpane.SetSizerProps(halign='right')

        self.setClockCheck.SetValue(self.setTime)
        self.setClockCheck.Enable(hasattr(self.device, 'setTime'))

        self.SetAffirmativeId(wx.ID_OK)
        self.Bind(wx.EVT_BUTTON, self.OnOK, id=wx.ID_OK)
        self.Bind(wx.EVT_BUTTON, self.OnCancel, id=wx.ID_CANCEL)

        # Restore the following if/when import and export are fixed.
        self.importBtn.Bind(wx.EVT_BUTTON, self.OnImportButton)
        self.exportBtn.Bind(wx.EVT_BUTTON, self.OnExportButton)

        self.Fit()
        self.SetMinSize((500, 480))
        self.SetSize((620, 700))
        wx.SetCursor(wx.NullCursor)

        if isWifi(self.device):
            self.pingTimer.Start(self.PING_INTERVAL)


    def buildUI(self):
        """ Construct and populate the UI based on the ConfigUI element.
        """
        try:
            rootEl = self.hints[0]
        except IndexError:
            raise endaq.device.ConfigError('No CONFIG.UI data for {}'.format(self.device))

        for el in rootEl:
            if not self.showWifi and el.name == 'WiFiSelectionTab':
                continue

            if el.name in base.TAB_TYPES:
                tabType = base.TAB_TYPES[el.name]
                tab = tabType(self.notebook, -1, element=el, root=self)

                if tabType == wifi_tab.WiFiSelectionTab:
                    self.wifiTab = tab

                self.hasCal = self.hasCal or isinstance(tab, special_tabs.FactoryCalibrationTab)

                if not tab.isAdvancedFeature or self.showAdvanced:
                    # noinspection unresolved-references
                    self.notebook.AddPage(tab, str(tab.label))
                    self.tabs.append(tab)

            elif el.name == "PostConfigMessage":
                self.postConfigMessage = el.value


    def updatePrefs(self):
        self.prefs['setTime'] = self.setClockCheck.GetValue()
        self.prefs['useUtc'] = self.useUtc


    def loadConfigUI(self):
        """ Read the UI definition from the device. For recorders with old
            firmware that doesn't generate a UI description, an appropriate
            generic version is created.
        """
        self.hints = self.device.config.getConfigUI()


    def applyConfigData(self, data: Dict[int, Any], reset: bool = True):
        """ Apply a dictionary of configuration data to the UI.

            :param data: The dictionary of config values, keyed by ConfigID.
            :param reset: If `True`, reset all the fields to their defaults
                before applying the configuration data.
        """
        if reset:
            for c in self.configItems.values():
                c.setToDefault()

        for k, v in data.items():
            try:
                self.configItems[k].setConfigValue(v)
            except KeyError:
                # logger.debug(f"Item {hex(k)} in config file not in UI, probably okay.")
                self.unknownConfigData[k] = v
            except AttributeError as err:
                logger.warning("Unexpected {} in ConfigDialog.applyConfigData(): {}"
                               .format(type(err).__name__, err))

        self.updateDisabledItems()


    def loadConfigData(self):
        """ Load config data from the recorder.
        """
        # Mostly for testing. Will probably be removed.
        if not self.device:
            self.configData.clear()
            self.origConfigData.clear()
        else:
            self.configData = self.device.config.getConfigValues(original=True)
            self.origConfigData = self.configData.copy()

        self._wifiEnabled = self.configData.get(0x18ff7f, None)

        self.applyConfigData(self.configData)
        return self.configData


    def updateConfigData(self):
        """ Update the dictionary of configuration data.
        """
        self.configData.clear()
        self.configData.update(self.configValues.toDict())
        self.configData.update(self.unknownConfigData)


    def updateDeviceConfig(self):
        """ Apply the config dialog's values to the `Recorder`.
        """
        # Clear device's config data (except unknown config values from file)
        for item in self.device.config.items.values():
            item.value = None

        self.updateConfigData()
        for k, v in self.configData.items():
            if k in self.device.config.items:
                self.device.config.items[k].configValue = v
                self.device.config.items[k].changed = True


    def encodeConfigData(self):
        """ Build an EBML-encodeable set of nested dictionaries containing the
            dialog's configuration values. Part of configuration export.
        """
        # FUTURE: Move all import/export into endaq.device
        self.updateDeviceConfig()
        return self.device.config._makeConfig()


    def saveConfigData(self):
        """ Save edited config data to the recorder.
        """
        maxVersion: int = max(self.device.config.supportedConfigVersions)
        version: int = self.device.config.configVersionRead or maxVersion

        if version < maxVersion:
            if version in self.device.config.supportedConfigVersions:
                # Prompt to save in old version.
                q = wx.MessageBox("Update configuration file version?\n\n"
                  f"The configuration data loaded from the device used an outdated format (v{version}).\n"
                  f"The recorder's firmware can use a later version (v{maxVersion}). Some newer configuration\n"
                  "options in the dialog may be lost if the older version is used.\n\n"
                  "'Yes' will save using the newer version (recommended).\n"
                  "'No' will save using the file's original version.",
                                  "Apply Configuration",
                                  wx.YES_NO | wx.YES_DEFAULT | wx.ICON_QUESTION,
                                  self)
                if q == wx.YES:
                    version = maxVersion
            else:
                version = maxVersion

        self.updateDeviceConfig()
        self.device.config.applyConfig(unknown=True, version=version)


    def configChanged(self):
        """ Check if the configuration data has been changed.
        """
        self.updateConfigData()

        def notDefault(d):
            """ Get IDs of items in config.cfg that are known and not default. """
            return set(k for k, v in d.items()
                       if k in self.configItems
                       and self.configValues[k] != self.configItems[k].default)

        oldKeys = notDefault(self.origConfigData)
        newKeys = notDefault(self.configData)

        if oldKeys != newKeys:
            return True

        # Chew through the dictionaries manually, to handle items that are the
        # same but have different data types (e.g. `True` and ``1``).
        for k in newKeys:
            if self.configData.get(k) != self.origConfigData.get(k):
                return True

        return False


    def updateDisabledItems(self):
        """ Enable or disable config items according to their `disableIf`
            expressions and/or their parent group/tab's check or enabled state.
        """
        for item in self.configItems.values():
            item.updateDisabled()


    def _setClock(self):
        """ Set the recorder's clock, if selected. Wraps `device.setTime()`
            and provides an error dialog box.
        """
        if self.setClockCheck.IsEnabled() and self.setClockCheck.GetValue():
            logger.info("Setting clock...")
            try:
                if self.wifiTab is not None:
                    #  Stop the scan thread first to avoid conflicts
                    self.wifiTab.shutdown()
                self.device.setTime()
            except Exception as err:
                logger.error(f"Error setting clock: {err!r}")
                showError("The recorder's clock could not be set.",
                          "Configure Device", parent=self, err=err,
                          style=wx.OK | wx.OK_DEFAULT | wx.ICON_WARNING)


    def _saveTabs(self) -> bool:
        """ Call each tab's `save()` method, if necessary.

            :return: `False` if any tab's `save()` failed (i.e., returned
                `False`), else `True`. Saving stops at the first failure of
                a non-Wi-Fi tab.
        """
        success = True
        for tab in self.tabs:
            if not isinstance(tab, wifi_tab.WiFiSelectionTab):
                if tab.save() is False:
                    logger.debug(f'Saving tab {tab.label!r} failed')
                    return False
            elif (self.applyWifiChangesCheck is not None and
                  self.applyWifiChangesCheck.GetValue()):
                if tab.save() is False:
                    logger.debug('Applying Wi-Fi changes failed')
                    success = False
        return success


    # ===========================================================================
    #
    # ===========================================================================

    def Destroy(self):
        """ Destroys the window safely.
        """
        # Just in case: make sure the timer has stopped prior to destruction.
        # It can cause a total interpreter crash if left running, so it's worth
        # a little redundancy.
        with suppress(Exception):
            if self.pingTimer.IsRunning():
                logger.debug(f'🛈 pingTimer still running, forcing shutdown! Device {self.device}')
                self.pingTimer.Stop()
        super().Destroy()


    def OnImportButton(self, _evt: Optional[wx.Event]):
        """ Handle the "Import..." button.
        """
        wildcard = "Exported configuration data (*.xcg)|*.xcg"

        with wx.FileDialog(self, message="Export Device Configuration",
                           style=wx.FD_OPEN, wildcard=wildcard) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                configio.importConfig(self.device, dlg.GetPath(),
                                      exclude=(0x8ff7f, 0x9ff7f,  # name, notes
                                               0x18ff7f, 0x19ff7f, 0x1aff7f,  # wi-fi stuff
                                               0x28ff7f, 0x29ff7f, 0x2aff7f))
                self.loadConfigData()


    def OnExportButton(self, _evt: Optional[wx.Event]):
        """ Handle the "Export..." button.
        """
        wildcard = "Exported configuration data (*.xcg)|*.xcg"
        if self.device.serial:
            defaultFile = "{}_config.xcg".format(self.device.serial)
        else:
            defaultFile = "config.xcg"

        with wx.FileDialog(self, message="Export Device Configuration",
                           defaultFile=defaultFile, wildcard=wildcard,
                           style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                try:
                    self.updateConfigData()
                    self.updateDeviceConfig()
                    configio.exportConfig(self.device, dlg.GetPath(), unknown=True)

                except ConfigError as err:
                    showError(str(err), "Configuration Export Failed",
                              parent=self, err=err, style=wx.OK | wx.ICON_EXCLAMATION)

                except Exception as err:
                    # TODO: More specific error message
                    logger.error('Could not export configuration ({}: {})'
                                 .format(type(err).__name__, err))
                    showError("The configuration data could not be exported to the "
                              "specified file.", "Configuration Export Failed",
                              parent=self, err=err, style=wx.OK | wx.ICON_EXCLAMATION)


    # ===========================================================================
    #
    # ===========================================================================


    def OnOK(self, evt: wx.Event):
        """ Handle dialog OK, saving changes.
        """
        self.updatePrefs()

        if self.IsModal():
            logger.debug(f'🛈 (modal dialog) stopping ping timer for {self.device}')
            self.pingTimer.Stop()
            evt.Skip()
            return

        # Nonmodal: apply the changes, then close.
        try:
            self.shutdown()
        except (PermissionError, CommunicationError) as err:
            _handleConfigError(err, self)
        self._finishNonmodal()


    def getResult(self) -> Optional[tuple]:
        """ Get the results of the configuration: `None` if cancelled, else
            the same tuple as returned by `configureRecorder()`.
        """
        if self.configData is None:
            return None
        msg = self.postConfigMessage or getattr(self.device, "POST_CONFIG_MSG", None)
        return (self.configData, self.setClockCheck.GetValue(), self.useUtc,
                self.device, msg)


    def _finishNonmodal(self):
        """ Clean up after a nonmodal dialog is finished (OK or cancelled):
            release the device, call the `onClose` callback, and destroy
            the dialog. Only runs once.
        """
        if self._finished:
            return
        self._finished = True

        result = self.getResult()

        logger.debug(f'🛈 stopping ping timer for {self.device}')
        self.pingTimer.Stop()

        # Try to ensure tab threads (e.g., Wi-Fi) have stopped. Redundant in
        # most cases, but needed in some error conditions.
        for t in self.tabs:
            if hasattr(t, 'shutdown'):
                t.shutdown()

        try:
            _releaseRecorder(self.device)
        except Exception as err:
            logger.warning(f'Error releasing {self.device}: {err!r}')

        try:
            if self.onClose:
                self.onClose(self, result)
        finally:
            self.Destroy()


    def shutdown(self, parent: Optional[wx.Window] = None) -> bool:
        """ Handle post-OK dialog shutdown.
        """
        logger.debug('Shutting down config dialog')
        parent = parent or self

        # Try to ensure Wi-Fi threads have stopped. Redundant in most cases, but
        # needed in some error conditions.
        for t in self.tabs:
            if hasattr(t, 'shutdown'):
                t.shutdown()

        try:
            wx.SetCursor(wx.Cursor(wx.CURSOR_WAIT))

            if not self.saveOnOk:
                self.updateConfigData()
                return

            # Check before saving, since saving updates the config data
            changed = self.configChanged()

            self.saveConfigData()

            # Handle other exceptions here if need be.

            tabsSaved = self._saveTabs()

            # Failing to set the clock doesn't count as a failure to apply
            # the configuration (it reports its own errors).
            self._setClock()

            # Reset the device so the changes take effect. Only reached if
            # the config data was saved without error.
            if not tabsSaved:
                logger.debug(f'Not all changes were applied; not resetting {self.device}')
            elif changed:
                self._resetDevice(parent)
            else:
                logger.debug(f'No configuration changes; not resetting {self.device}')

        except (IOError, WindowsError) as err:
            if self.DEBUG and not isCompiled():
                raise

            msg = ("An error occurred when trying to update the recorder's "
                   "configuration data.\n\n")
            if err.errno == errno.ENOENT:
                msg += "The recorder appears to have been removed"
            elif err.errno:
                msg += os.strerror(err.errno)
            else:
                msg += str(err)

            if self.showAdvanced:
                if err.errno in errno.errorcode:
                    msg += " ({})".format(errno.errorcode[err.errno])
                else:
                    msg += " (error code {})".format(err.errno)

            showError(msg, "Configuration Error", parent=parent, err=err)
            return

        except Exception as err:
            if self.DEBUG and not isCompiled():
                raise

            msg = ("An unexpected {} occurred when trying to update the "
                   "recorder's configuration data.\n\n".format(type(err).__name__))
            if self.showAdvanced:
                msg += str(err).capitalize()

            showError(msg, "Configuration Error", parent=parent, err=err)
            return

        finally:
            wx.SetCursor(wx.NullCursor)


    def _resetDevice(self, parent: Optional[wx.Window] = None):
        """ Reset the device after its configuration has been applied. A
            failure is reported, but doesn't affect the saved configuration.
        """
        if isGateway(self.device):
            # Resetting a gateway would disconnect the devices that use it
            logger.debug(f'{self.device} is a gateway; not resetting')
            return

        if not getattr(self.device, 'hasCommandInterface', False):
            logger.debug(f'{self.device} has no command interface; not resetting')
            return

        try:
            logger.debug(f'Resetting {self.device} after configuration')
            # FUTURE: This may need a callback to prevent the GUI from
            # getting flagged 'not responding.'
            self.device.command.reset(wait=False)
        except (NotImplementedError, UnsupportedFeature) as err:
            # Older firmware/interfaces without reset support
            logger.debug(f'{self.device} does not support reset: {err!r}')
        except CommandError as err:
            if err.errno in (DeviceStatusCode.ERR_UNKNOWN_COMMAND,
                             DeviceStatusCode.ERR_INVALID_COMMAND):
                # Older firmware doesn't recognize the command
                logger.debug(f'{self.device} does not support reset: {err!r}')
            else:
                self._showResetError(err, parent)
        except Exception as err:
            self._showResetError(err, parent)


    def _showResetError(self, err: Exception, parent: Optional[wx.Window] = None):
        """ Report a failure to reset the device after configuration. In
            debug mode (when not compiled), the error is re-raised instead.

            :param err: The exception raised when attempting the reset.
            :param parent: The parent window for the error message. Defaults
                to the dialog itself.
        """
        if self.DEBUG and not isCompiled():
            raise err
        logger.warning(f'Failed to reset {self.device} after configuration: {err!r}')
        showError("The configuration was saved, but the device could not be reset.\n\n"
                  "Some changes may not take effect until the device is restarted.",
                  "Configure Device",
                  parent=parent or self, err=err,
                  style=wx.OK | wx.ICON_WARNING)


    def OnCancel(self, evt: wx.Event):
        """ Handle dialog cancel, prompting the user to discard any changes.
        """
        if wx.GetKeyState(wx.WXK_CONTROL) and wx.GetKeyState(wx.WXK_SHIFT):
            evt.Skip()
            return

        if not self.confirmDiscard():
            return

        if self.IsModal():
            evt.Skip()
        else:
            self._finishNonmodal()


    def confirmDiscard(self) -> bool:
        """ Prompt the user to discard changes (if any were made). If
            changes are to be discarded, the dialog's `configData` is
            set to `None` (indicating it was cancelled).

            :return: `True` if there were no changes, or the user chose to
                discard them; `False` if the user declined.
        """
        if self.configChanged():
            q = showError("Discard changes?\n\n"
                          'Some configuration changes may not have been applied.',
                          "Configure Device",
                          parent=self,
                          style=(wx.YES_NO | wx.NO_DEFAULT | wx.ICON_INFORMATION))
            if q != wx.YES:
                return False

        # If cancelled, the returned configuration data is `None`
        self.configData = None
        return True


    def closeForParent(self) -> bool:
        """ Close a nonmodal dialog when its parent is closing, prompting
            the user to discard any changes.

            :return: `True` if the dialog closed, `False` if the user
                chose to keep it open.
        """
        if self._finished:
            return True
        self.Raise()
        if not self.confirmDiscard():
            return False
        self._finishNonmodal()
        return True


    def OnPingTimer(self, _evt):
        """ Handle the 'ping' timer (keeps 'periodic' devices awake).
        """
        logger.debug(f"🛈 Sending 'keep alive' ping to {self.device}")
        DeviceCommandThread(None, self.device, self.device.command.ping,
                            kwargs={'timeout': 2})


# ===============================================================================
#
# ===============================================================================

# Devices whose lock ID was set by `_prepareRecorder()` (and should be cleared
# by `_releaseRecorder()`). Devices locked prior to configuration aren't included.
_LOCKED_FOR_CONFIG: 'weakref.WeakSet[Recorder]' = weakref.WeakSet()


def _prepareRecorder(path: Union[str, endaq.device.Recorder],
                     parent: Optional[wx.Window] = None) -> Optional[Recorder]:
    """ Get a recorder and prepare it for configuration (e.g., set the
        lock ID on a remote device). Shows an error if the device cannot
        be configured.

        :param path: The `Recorder` instance of the device to configure,
            or the path to the data recorder.
        :param parent: The parent window for error messages, or `None`.
        :return: The prepared `Recorder`, or `None` if it can't be
            configured. A returned device should be released with
            `_releaseRecorder()` when configuration is complete.
    """
    if isinstance(path, endaq.device.Recorder):
        dev = path
        path = dev.path
    else:
        dev = endaq.device.getRecorder(path)

    if not dev:
        msg = "Path '{}' does not appear to be a recorder".format(path)

        showError(msg, "Configuration Error",
                  parent=parent,
                  style=wx.OK | wx.OK_DEFAULT | wx.ICON_ERROR)
        return None

    if isinstance(dev.command, MQTTCommandInterface):
        alreadyLocked, _ = dev.command.isLocked()
        logger.debug("Setting LockID")
        dev.command.setLockID()
        if alreadyLocked:
            logger.debug(f"{dev} had a LockID before configuring; it will not be cleared")
        else:
            _LOCKED_FOR_CONFIG.add(dev)

    try:
        hasConfigUI = bool(dev.config.getConfigUI())
    except Exception:
        _releaseRecorder(dev)
        raise

    if not hasConfigUI:
        _releaseRecorder(dev)
        showError("Could not configure recorder\n\n"
                  "Valid configuration UI data could not be retrieved for the device.",
                  "Configuration Error",
                  parent=parent)
        return None

    return dev


def _releaseRecorder(dev: Recorder):
    """ Release a device prepared by `_prepareRecorder()` (e.g., clear the
        lock ID on a remote device). A lock ID that was set before the
        device was prepared is left in place.
    """
    if dev in _LOCKED_FOR_CONFIG:
        _LOCKED_FOR_CONFIG.discard(dev)
        # TODO: Need to catch clearLockID() errors (e.g., timeout)!
        logger.debug("Clearing LockID")
        dev.command.clearLockID()


def _handleConfigError(err: Exception, parent: Optional[wx.Window] = None):
    """ Show an error message for a `PermissionError` or
        `CommunicationError` raised while configuring a device.
    """
    if isinstance(err, PermissionError):
        showError("Another process appears to have control of the device.\n\n"
                  "Close other application that could be using the recorder and try again.",
                  "Configuration Error",
                  parent=parent)
    else:
        showError("An error occurred communicating with the device.\n\n"
                  "If any configuration changes were made, they may not have been applied.",
                  "Configuration Error",
                  err=err, parent=parent)


def configureRecorder(path: Union[str, endaq.device.Recorder],
                      setTime: bool = True,
                      useUtc: bool = True,
                      parent: Optional[wx.Window] = None,
                      saveOnOk: bool = True,
                      showAdvanced: bool = False,
                      icon: Optional[wx.Icon] = None,
                      debug: bool = __DEBUG__) -> Union[tuple, None]:
    """ Create the (modal) configuration dialog for a recording device.

        :param path: The `Recorder` instance of the device to configure,
            or the path to the data recorder (e.g. a mount point under
            *NIX or a drive letter under Windows) if mounted as a drive.
        :param setTime: If `True`, the checkbox to set the device's clock
            on save will be checked by default.
        :param useUtc: If `True`, the 'in UTC' checkbox for wake times will
            be checked by default.
        :param parent: The parent window, or `None`.
        :param saveOnOk: If `False`, exiting the dialog with OK will not save
            to the recorder. Primarily for debugging.
        :param showAdvanced: If `True`, show configuration options flagged
            as 'advanced.'
        :param icon: An icon to appear in the window's titlebar (not
            visible in all operating systems/window managers).
        :param debug: If `True`, show/log debugging messages.
        :return: `None` if configuration was cancelled, else a tuple
            containing:
                * The data written to the recorder (a nested dictionary)
                * Whether `setTime` was checked before save
                * Whether `useUTC` was checked before save
                * The configured device itself
                * The post-configuration message (could be `None`)
    """
    try:
        dev = _prepareRecorder(path, parent)
    except (PermissionError, CommunicationError) as err:
        _handleConfigError(err, parent)
        return None

    if dev is None:
        return None

    try:
        with ConfigDialog(parent, device=dev, setTime=setTime,
                          useUtc=useUtc, saveOnOk=saveOnOk,
                          showAdvanced=showAdvanced,
                          wifi=not isinstance(dev.command, MQTTCommandInterface),
                          icon=icon, debug=debug) as dlg:
            q = dlg.ShowModal()
            if q == wx.ID_OK:
                dlg.shutdown()

            return dlg.getResult()

    except (PermissionError, CommunicationError) as err:
        _handleConfigError(err, parent)
        return None

    finally:
        _releaseRecorder(dev)


def openConfigDialog(recorder: Recorder,
                     parent: Optional[wx.Window],
                     onClose: Optional[Callable[[ConfigDialog, Optional[tuple]], None]] = None,
                     setTime: bool = True,
                     useUtc: bool = True,
                     saveOnOk: bool = True,
                     showAdvanced: bool = False,
                     icon: Optional[wx.Icon] = None,
                     debug: bool = __DEBUG__) -> Optional[ConfigDialog]:
    """ Create and show a nonmodal configuration dialog for a recording
        device. Arguments are the same as `configureRecorder()`, plus:

        :param onClose: A function called when the dialog closes, taking
            the dialog and its result (the same as returned by
            `configureRecorder()`; `None` if cancelled) as arguments.
        :return: The new `ConfigDialog`, or `None` if the device could
            not be configured.

        Note: `parent` is used for positioning and error messages, but the
        dialog itself is created without a parent (an owned window always
        stays in front of its owner). The caller is responsible for closing
        the dialog when `parent` closes.
    """
    try:
        dev = _prepareRecorder(recorder, parent)
    except (PermissionError, CommunicationError) as err:
        _handleConfigError(err, parent)
        return None

    if dev is None:
        return None

    try:
        dlg = ConfigDialog(None, device=dev, setTime=setTime,
                           useUtc=useUtc, saveOnOk=saveOnOk,
                           showAdvanced=showAdvanced,
                           wifi=not isinstance(dev.command, MQTTCommandInterface),
                           icon=icon, debug=debug, onClose=onClose,
                           style=(wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER
                                  | wx.DIALOG_NO_PARENT))
    except (PermissionError, CommunicationError) as err:
        _releaseRecorder(dev)
        _handleConfigError(err, parent)
        return None
    except Exception:
        _releaseRecorder(dev)
        raise

    # Without a parent, `CentreOnParent()` won't work; center it manually.
    if parent:
        rect = parent.GetScreenRect()
        w, h = dlg.GetSize()
        x = rect.x + (rect.width - w) // 2
        y = rect.y + (rect.height - h) // 2

        # Keep it on the same display as the parent
        displayNum = wx.Display.GetFromWindow(parent)
        if displayNum != wx.NOT_FOUND:
            area = wx.Display(displayNum).GetClientArea()
            x = max(area.x, min(x, area.x + area.width - w))
            y = max(area.y, min(y, area.y + area.height - h))

        dlg.SetPosition((x, y))
    else:
        dlg.CentreOnScreen()

    dlg.Show()
    return dlg
