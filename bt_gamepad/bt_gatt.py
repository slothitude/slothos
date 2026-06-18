"""BlueZ GATT server — HID over GATT Profile (HOGP) + Device Information.

Exposes a GATT application at /slothos/hogp containing:

  Device Information Service (0x180A)
    ├─ Manufacturer Name  (0x2A29, read)        "SlothOS"
    ├─ Model Number       (0x2A24, read)        "RG35XX H"
    └─ PnP ID             (0x2A50, read)        Vendor=0x1D6B/Product=0x0001

  HID Service (0x1812)
    ├─ Protocol Mode      (0x2A4E, read + wwresp) 0x01 (Report mode)
    ├─ HID Information    (0x2A4A, read)          bcdHID=0x0111, country=0x21, flags=0x02
    ├─ Report Map         (0x2A4B, read)          our HID descriptor
    ├─ HID Control Point  (0x2A4C, wwresp)        1-byte write (suspend/wake)
    └─ Report (Input)     (0x2A4D, read + notify) 10-byte input reports
        └─ Report Reference desc (0x2908)         [ReportID=1, ReportType=Input]

Wire format for Report notifications (HOGP spec §3.2.2):
    byte 0   : ReportID (1)
    bytes 1..: report body (9 bytes: btn_lo, btn_hi, hat, X, Y, Z, Rz, Rx, Ry)

Calling code supplies `get_report_body() -> bytes` (the 9-byte body). We notify
on every call to send_report() (the caller decides throttling — main.py does
120 Hz dirty-state polling).
"""

import logging
from typing import Callable, Optional

import dbus
import dbus.service

log = logging.getLogger("bt_gamepad.gatt")

GATT_MANAGER_IFACE = "org.bluez.GattManager1"
GATT_SERVICE_IFACE = "org.bluez.GattService1"
GATT_CHRC_IFACE = "org.bluez.GattCharacteristic1"
GATT_DESC_IFACE = "org.bluez.GattDescriptor1"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

# --- UUIDs ----------------------------------------------------------------
UUID_DEVICE_INFO = "0000180a-0000-1000-8000-00805f9b34fb"
UUID_HID = "00001812-0000-1000-8000-00805f9b34fb"
UUID_MFR_NAME = "00002a29-0000-1000-8000-00805f9b34fb"
UUID_MODEL_NUMBER = "00002a24-0000-1000-8000-00805f9b34fb"
UUID_PNP_ID = "00002a50-0000-1000-8000-00805f9b34fb"
UUID_HID_INFO = "00002a4a-0000-1000-8000-00805f9b34fb"
UUID_REPORT_MAP = "00002a4b-0000-1000-8000-00805f9b34fb"
UUID_HID_CTRL = "00002a4c-0000-1000-8000-00805f9b34fb"
UUID_REPORT = "00002a4d-0000-1000-8000-00805f9b34fb"
UUID_PROTOCOL_MODE = "00002a4e-0000-1000-8000-00805f9b34fb"
UUID_REPORT_REF = "00002908-0000-1000-8000-00805f9b34fb"

APP_PATH = "/slothos/hogp"
DIS_SRV_PATH = APP_PATH + "/devinfo"
HID_SRV_PATH = APP_PATH + "/hid"
HID_REPORT_PATH = HID_SRV_PATH + "/report"


# ============================================================ characteristics
class _Characteristic(dbus.service.Object):
    """Base GATT characteristic. Subclasses set _uuid, _flags, _value."""

    def __init__(self, bus, path, uuid, flags, value=b""):
        super().__init__(bus, path)
        self._bus = bus
        self._path = path
        self._uuid = uuid
        self._flags = flags
        self._value = bytearray(value)
        self._descs: list = []   # child descriptors (e.g. Report Reference)

    @dbus.service.method(GATT_CHRC_IFACE, in_signature="", out_signature="ay")
    def ReadValue(self):
        log.debug("ReadValue %s", self._uuid)
        return dbus.Array([dbus.Byte(b) for b in self._value], signature="y")

    @dbus.service.method(GATT_CHRC_IFACE, in_signature="a{sv}", out_signature="")
    def AcquireWrite(self, options):
        # We don't support fd-based writes; fallback to WriteValue.
        raise dbus.exceptions.DBusException(
            "org.bluez.Error.NotSupported", "AcquireWrite not supported"
        )

    @dbus.service.method(GATT_CHRC_IFACE, in_signature="a{sv}", out_signature="")
    def AcquireNotify(self, options):
        raise dbus.exceptions.DBusException(
            "org.bluez.Error.NotSupported", "AcquireNotify not supported"
        )

    @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        if interface != GATT_CHRC_IFACE:
            return {}
        return {
            "Service": dbus.ObjectPath(self._path.rsplit("/", 1)[0]),
            "UUID": dbus.String(self._uuid),
            "Flags": dbus.Array(self._flags, signature="s"),
        }

    @dbus.service.method(PROPS_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface, prop):
        return self.GetAll(interface).get(prop)

    @property
    def path(self):
        return self._path


class _ReadCharacteristic(_Characteristic):
    """Read-only characteristic with a fixed value."""

    def __init__(self, bus, path, uuid, value):
        super().__init__(bus, path, uuid, ["read"], value)


class _WriteNoRespCharacteristic(_Characteristic):
    def __init__(self, bus, path, uuid):
        super().__init__(bus, path, uuid, ["write-without-response"], b"\x00")

    @dbus.service.method(GATT_CHRC_IFACE, in_signature="aya{sv}", out_signature="")
    def WriteValue(self, value, options):
        log.info("WriteValue %s value=%s", self._uuid, bytes(value).hex())


class _ProtocolModeCharacteristic(_Characteristic):
    """Protocol Mode — read + write-without-response. Boot=0 / Report=1."""

    def __init__(self, bus, path):
        super().__init__(bus, path, UUID_PROTOCOL_MODE,
                         ["read", "write-without-response"], b"\x01")

    @dbus.service.method(GATT_CHRC_IFACE, in_signature="aya{sv}", out_signature="")
    def WriteValue(self, value, options):
        if len(value) >= 1:
            self._value[0] = int(value[0]) & 0xFF
            log.info("protocol mode set to %d", self._value[0])


class _ReportCharacteristic(_Characteristic):
    """Input Report — read + notify. Holds the latest 10-byte report.

    Caller invokes .notify(body) with a fresh 9-byte body; we prepend the
    ReportID byte (1) and emit a PropertiesChanged signal that BlueZ relays
    to the connected host as a GATT notification.
    """

    REPORT_ID = 1
    BODY_BYTES = 9   # btn_lo, btn_hi, hat, X, Y, Z, Rz, Rx, Ry

    def __init__(self, bus, path):
        super().__init__(bus, path, UUID_REPORT,
                         ["read", "notify"], b"\x01" + b"\x00" * 9)
        self._notifying = False

    @dbus.service.method(GATT_CHRC_IFACE, in_signature="", out_signature="")
    def StartNotify(self):
        self._notifying = True
        log.info("host subscribed to report notifications")
        # BlueZ needs a PropertiesChanged to update the Notifying property.
        self.PropertiesChanged(GATT_CHRC_IFACE,
                               {"Notifying": dbus.Boolean(True)}, [])

    @dbus.service.method(GATT_CHRC_IFACE, in_signature="", out_signature="")
    def StopNotify(self):
        self._notifying = False
        log.info("host unsubscribed from report notifications")
        self.PropertiesChanged(GATT_CHRC_IFACE,
                               {"Notifying": dbus.Boolean(False)}, [])

    @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        if interface != GATT_CHRC_IFACE:
            return {}
        return {
            "Service": dbus.ObjectPath(self._path.rsplit("/", 1)[0]),
            "UUID": dbus.String(self._uuid),
            "Flags": dbus.Array(self._flags, signature="s"),
            "Notifying": dbus.Boolean(self._notifying),
        }

    def notify(self, body: bytes) -> bool:
        """Emit a notification carrying ReportID + body. Returns False if no host
        is subscribed."""
        if not self._notifying:
            return False
        if len(body) != self.BODY_BYTES:
            log.warning("notify body wrong size %d != %d",
                        len(body), self.BODY_BYTES)
            return False
        frame = bytes([self.REPORT_ID]) + body
        self._value = bytearray(frame)
        # BlueZ reads back the Value property when relaying the notification.
        self.PropertiesChanged(GATT_CHRC_IFACE,
                               {"Value": dbus.Array(
                                   [dbus.Byte(b) for b in frame], signature="y")},
                               [])
        return True


class _ReportReferenceDescriptor(dbus.service.Object):
    """Report Reference descriptor (0x2908) — 2 bytes [ReportID, ReportType].

    Tells the host which Report ID + type this Report characteristic carries.
    Type: 1=Input, 2=Output, 3=Feature.
    """

    def __init__(self, bus, path, report_id=1, report_type=1):
        super().__init__(bus, path)
        self._path = path
        self._value = bytes([report_id, report_type])

    @dbus.service.method(GATT_DESC_IFACE, in_signature="", out_signature="ay")
    def ReadValue(self):
        return dbus.Array([dbus.Byte(b) for b in self._value], signature="y")

    @dbus.service.method(GATT_DESC_IFACE, in_signature="aya{sv}", out_signature="")
    def WriteValue(self, value, options):
        # Read-only descriptor in practice; tolerate writes silently.
        pass

    @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        if interface != GATT_DESC_IFACE:
            return {}
        return {
            "Characteristic": dbus.ObjectPath(self._path.rsplit("/", 1)[0]),
            "UUID": dbus.String(UUID_REPORT_REF),
            "Flags": dbus.Array(["read"], signature="s"),
        }

    @dbus.service.method(PROPS_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface, prop):
        return self.GetAll(interface).get(prop)


# ============================================================ services
class _Service(dbus.service.Object):
    """Base GATT primary service. Holds characteristic children."""

    def __init__(self, bus, path, uuid, primary=True):
        super().__init__(bus, path)
        self._bus = bus
        self._path = path
        self._uuid = uuid
        self._primary = primary
        self._chars: list = []   # child characteristic objects

    @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        if interface != GATT_SERVICE_IFACE:
            return {}
        return {
            "UUID": dbus.String(self._uuid),
            "Primary": dbus.Boolean(self._primary),
            # Device + Includes are optional and omitted.
        }

    @dbus.service.method(PROPS_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface, prop):
        return self.GetAll(interface).get(prop)

    def managed_objects(self) -> list:
        """Return [self, *chars, *descriptors] for ObjectManager enumeration."""
        objs = [self]
        for ch in self._chars:
            objs.append(ch)
            if hasattr(ch, "_descs"):
                objs.extend(ch._descs)
        return objs


class _DeviceInfoService(_Service):
    def __init__(self, bus):
        super().__init__(bus, DIS_SRV_PATH, UUID_DEVICE_INFO)
        self._chars = [
            _ReadCharacteristic(bus, DIS_SRV_PATH + "/mfr", UUID_MFR_NAME,
                                b"SlothOS"),
            _ReadCharacteristic(bus, DIS_SRV_PATH + "/model", UUID_MODEL_NUMBER,
                                b"RG35XX H"),
            # PnP ID: src=USB (0x02), VID=0x1D6B, PID=0x0001, version=0x0001.
            _ReadCharacteristic(bus, DIS_SRV_PATH + "/pnp", UUID_PNP_ID,
                                bytes([0x02, 0x6B, 0x1D, 0x01, 0x00, 0x01, 0x00])),
        ]


class _HIDService(_Service):
    def __init__(self, bus, descriptor_bytes: bytes):
        super().__init__(bus, HID_SRV_PATH, UUID_HID)
        # HID Information: bcdHID=0x0111 (1.11), country=0x21 (US),
        # flags=0x02 (Normally Connectable).
        info = _ReadCharacteristic(bus, HID_SRV_PATH + "/info", UUID_HID_INFO,
                                   bytes([0x11, 0x01, 0x21, 0x02]))
        # Report Map — the actual HID Report Descriptor bytes.
        rmap = _ReadCharacteristic(bus, HID_SRV_PATH + "/map", UUID_REPORT_MAP,
                                   bytes(descriptor_bytes))
        # HID Control Point — write-without-response (host sends suspend/wake).
        ctrl = _WriteNoRespCharacteristic(bus, HID_SRV_PATH + "/ctrl",
                                          UUID_HID_CTRL)
        # Protocol Mode — Report (1) by default.
        proto = _ProtocolModeCharacteristic(bus, HID_SRV_PATH + "/proto")
        # The Input Report characteristic. This is what the daemon pokes to
        # push button/axis updates to the host.
        report = _ReportCharacteristic(bus, HID_REPORT_PATH)
        ref = _ReportReferenceDescriptor(bus, HID_REPORT_PATH + "/ref",
                                         report_id=1, report_type=1)
        report._descs = [ref]
        self._chars = [info, rmap, ctrl, proto, report]
        self.report = report


# ============================================================ application
class GattApplication(dbus.service.Object):
    """Root GATT application. Implements org.freedesktop.DBus.ObjectManager so
    BlueZ can enumerate our services/characteristics/descriptors."""

    def __init__(self, bus: dbus.Bus, descriptor_bytes: bytes):
        super().__init__(bus, APP_PATH)
        self._bus = bus
        self.dis = _DeviceInfoService(bus)
        # HID temporarily disabled to isolate the registration issue.
        # self.hid = _HIDService(bus, descriptor_bytes)
        # self.report = self.hid.report
        self.hid = None
        self.report = None

    @dbus.service.method("org.freedesktop.DBus.ObjectManager",
                         in_signature="", out_signature="a{oa{sa{sv}}}")
    def GetManagedObjects(self):
        """Return {object_path: {interface: {prop: value}}} for all our children.

        All path keys must be dbus.ObjectPath so they encode as 'o' not 's';
        inner dicts must carry the right element signatures or g_dbus_client
        in bluetoothd silently drops them ("No object received").
        """
        log.info("GetManagedObjects called")
        response: dict = {}
        services = [s for s in (self.dis, self.hid) if s is not None]
        for service in services:
            response[dbus.ObjectPath(service._path)] = dbus.Dictionary({
                GATT_SERVICE_IFACE: dbus.Dictionary(
                    service.GetAll(GATT_SERVICE_IFACE), signature="sv"),
            }, signature="sa{sv}")
            for ch in service._chars:
                response[dbus.ObjectPath(ch._path)] = dbus.Dictionary({
                    GATT_CHRC_IFACE: dbus.Dictionary(
                        ch.GetAll(GATT_CHRC_IFACE), signature="sv"),
                }, signature="sa{sv}")
                for desc in getattr(ch, "_descs", []):
                    response[dbus.ObjectPath(desc._path)] = dbus.Dictionary({
                        GATT_DESC_IFACE: dbus.Dictionary(
                            desc.GetAll(GATT_DESC_IFACE), signature="sv"),
                    }, signature="sa{sv}")
        log.info("GetManagedObjects returning %d objects", len(response))
        return response


def register_application(
    bus: dbus.Bus,
    adapter_path: str,
    descriptor_bytes: bytes,
) -> GattApplication:
    """Register the HOGP application on the given adapter."""
    app = GattApplication(bus, descriptor_bytes)
    log.info("created GattApplication at %s; bus unique name=%s",
             APP_PATH, bus.get_unique_name())
    mgr = dbus.Interface(bus.get_object("org.bluez", adapter_path),
                         GATT_MANAGER_IFACE)
    mgr.RegisterApplication(dbus.ObjectPath(APP_PATH), dbus.Dictionary({}, signature="sv"))
    log.info("GATT application registered at %s on %s", APP_PATH, adapter_path)
    return app
