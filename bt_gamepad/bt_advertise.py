"""BlueZ LEAdvertisement1 — broadcast us as a BLE HID gamepad.

Registers an advertisement of type "peripheral" carrying:
  * ServiceUUIDs: 00001812-... (HID over GATT)
  * Appearance:   0x03C4 (Gamepad)
  * Discoverable: true
  * LocalName:    "SlothOS Controller"

Once registered, scanning hosts (phone) see "SlothOS Controller" classified
as a gamepad. Pairing flows through standard LE Secure Connections (Numeric
Comparison or Just Works depending on the host's IO capabilities).
"""

import logging

import dbus
import dbus.service
from gi.repository import GLib

log = logging.getLogger("bt_gamepad.advertise")

LE_ADVERTISING_MANAGER_IFACE = "org.bluez.LEAdvertisingManager1"
LE_ADVERTISEMENT_IFACE = "org.bluez.LEAdvertisement1"

HID_SERVICE_UUID = "00001812-0000-1000-8000-00805f9b34fb"
APPEARANCE_GAMEPAD = 0x03C4


class Advertisement(dbus.service.Object):
    """A single LE advertisement of type 'peripheral'."""

    def __init__(self, bus: dbus.Bus, object_path: str, local_name: str) -> None:
        super().__init__(bus, object_path)
        self._bus = bus
        self._path = object_path
        self._local_name = local_name
        self._includes = ["tx-power"]
        self._discoverable = True

    @dbus.service.method(LE_ADVERTISEMENT_IFACE, in_signature="", out_signature="")
    def Release(self) -> None:
        log.info("advertisement released")

    @dbus.service.method("org.freedesktop.DBus.Properties",
                         in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface: str) -> dict:
        if interface != LE_ADVERTISEMENT_IFACE:
            return {}
        return {
            "Type": dbus.String("peripheral"),
            "ServiceUUIDs": dbus.Array([HID_SERVICE_UUID], signature="s"),
            "Appearance": dbus.UInt16(APPEARANCE_GAMEPAD),
            "LocalName": dbus.String(self._local_name),
            "Discoverable": dbus.Boolean(self._discoverable),
            "Includes": dbus.Array(self._includes, signature="s"),
        }

    @dbus.service.method("org.freedesktop.DBus.Properties",
                         in_signature="ss", out_signature="v")
    def Get(self, interface: str, prop: str):
        return self.GetAll(interface).get(prop)

    @dbus.service.method("org.freedesktop.DBus.Properties",
                         in_signature="ssv", out_signature="")
    def Set(self, interface: str, prop: str, value):
        # Advertisement properties are immutable after registration; no-op.
        pass

    @property
    def path(self) -> str:
        return self._path


def register_advertisement(bus: dbus.Bus, adapter_path: str, object_path: str,
                           local_name: str = "SlothOS Controller") -> Advertisement:
    """Register a peripheral advertisement on the given adapter.

    adapter_path example: '/org/bluez/hci0'
    object_path:          our D-Bus path for the Advertisement object
    """
    mgr = dbus.Interface(bus.get_object("org.bluez", adapter_path),
                         LE_ADVERTISING_MANAGER_IFACE)
    ad = Advertisement(bus, object_path, local_name)
    # RegisterAdvertisement(object_path, options) — options is an empty dict.
    mgr.RegisterAdvertisement(dbus.ObjectPath(object_path), dbus.Dictionary({}, signature="sv"))
    log.info("advertisement registered at %s on %s", object_path, adapter_path)
    return ad
