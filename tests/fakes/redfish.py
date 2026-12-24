"""Fake python-redfish-library backed by an in-memory iLO, for the unit tests only.

Models what the plugin relies on: session login/logout, the service root
being readable without a session, HTTP 401 for an expired session, and a
Thermal / BIOS resource that only accepts one specific PATCH shape.
"""
import time

ILO = {}


def reset():
    ILO.clear()
    ILO.update({
        "valid_sessions": set(),
        "next_session": 0,
        "logins": 0,
        "patches": [],
        "delay": 0.0,
        "client_kwargs": None,
        "min_fan": 20,
        "thermal": "OptimalCooling",
        "power_regulator": "DynamicPowerSavings",
        # BIOS settings object: a new value waits here until a reboot.
        "power_regulator_pending": None,
        # Set to an exception instance to simulate an unreachable iLO.
        "fail_get": None,
        "fail_patch": None,
        "system_health": "OK",
    })


reset()


class Response:
    def __init__(self, status, data=None):
        self.status = status
        self.dict = data or {}


def _tree():
    return {
        "/redfish/v1/": {
            "Systems": {"@odata.id": "/redfish/v1/Systems/"},
            "Chassis": {"@odata.id": "/redfish/v1/Chassis/"},
            "Managers": {"@odata.id": "/redfish/v1/Managers/"},
        },
        "/redfish/v1/Systems/": {"Members": [{"@odata.id": "/redfish/v1/Systems/1/"}]},
        "/redfish/v1/Systems/1/": {
            "HostName": "srv", "PowerState": "On", "SerialNumber": "SN1",
            "Model": "ProLiant DL360 Gen10", "BiosVersion": "U32",
            "Status": {"Health": ILO["system_health"]},
        },
        "/redfish/v1/Systems/1/Bios": {
            "Attributes": {"PowerRegulator": ILO["power_regulator"]},
            "@Redfish.Settings": {"SettingsObject": {"@odata.id": "/redfish/v1/Systems/1/Bios/Settings/"}},
        },
        "/redfish/v1/Systems/1/Bios/Settings/": {
            "Attributes": {"PowerRegulator": ILO["power_regulator_pending"] or ILO["power_regulator"]},
        },
        "/redfish/v1/Chassis/": {"Members": [{"@odata.id": "/redfish/v1/Chassis/1/"}]},
        "/redfish/v1/Chassis/1/Thermal": {
            "Temperatures": [
                {"Name": "01-Inlet Ambient", "ReadingCelsius": 22},
                {"Name": "02-CPU 1", "ReadingCelsius": 40},
            ],
            "Oem": {"Hpe": {"FanPercentMinimum": ILO["min_fan"], "ThermalConfiguration": ILO["thermal"]}},
        },
        "/redfish/v1/Managers/": {"Members": [{"@odata.id": "/redfish/v1/Managers/1/"}]},
        "/redfish/v1/Managers/1/": {"FirmwareVersion": "iLO 5 v2.90"},
        "/redfish/v1/Managers/1/EthernetInterfaces": {
            "Members": [{"@odata.id": "/redfish/v1/Managers/1/EthernetInterfaces/1/"}]},
        "/redfish/v1/Managers/1/EthernetInterfaces/1/": {
            "IPv4Addresses": [{"Address": "10.0.0.5"}], "MACAddress": "aa:bb:cc:dd:ee:ff"},
        "/redfish/v1/Systems/1/Storage": {"Members": [{"@odata.id": "/redfish/v1/Systems/1/Storage/DE00/"}]},
        "/redfish/v1/Systems/1/Storage/DE00/": {
            "Name": "Controller", "Status": {"Health": "OK"},
            "Drives": [{"@odata.id": "/redfish/v1/Systems/1/Storage/DE00/Drives/0/"}]},
        "/redfish/v1/Systems/1/Storage/DE00/Drives/0/": {
            "Status": {"Health": "OK"}, "CapacityBytes": 480e9, "MediaType": "SSD",
            "Oem": {"Hpe": {"SSDEnduranceUtilizationPercentage": 3}}},
    }


NOT_WRITABLE = {"error": {"@Message.ExtendedInfo": [{"MessageId": "Base.1.0.PropertyNotWritableOrUnknown"}]}}


class Client:
    def __init__(self, **kwargs):
        ILO["client_kwargs"] = kwargs
        self.session = None

    def login(self, auth=None):
        ILO["logins"] += 1
        ILO["next_session"] += 1
        self.session = ILO["next_session"]
        ILO["valid_sessions"].add(self.session)

    def logout(self):
        ILO["valid_sessions"].discard(self.session)

    def get(self, path):
        time.sleep(ILO["delay"])
        if ILO["fail_get"] is not None:
            raise ILO["fail_get"]
        tree = _tree()
        if path == "/redfish/v1/":
            return Response(200, tree[path])  # service root needs no session
        if self.session not in ILO["valid_sessions"]:
            return Response(401)
        return Response(200, tree[path]) if path in tree else Response(404)

    def patch(self, path, body=None):
        ILO["patches"].append((path, body))
        if ILO["fail_patch"] is not None:
            raise ILO["fail_patch"]
        if self.session not in ILO["valid_sessions"]:
            return Response(401)
        hpe = body.get("Oem", {}).get("Hpe", {})
        if path == "/redfish/v1/Chassis/1/Thermal" and "FanPercentMinimum" in hpe:
            ILO["min_fan"] = hpe["FanPercentMinimum"]
            return Response(200)
        if path == "/redfish/v1/Chassis/1/Thermal" and hpe.get("ThermalConfiguration") == "IncreasedCooling":
            ILO["thermal"] = "IncreasedCooling"
            return Response(200)
        if path == "/redfish/v1/Systems/1/Bios/Settings/" and body.get("Attributes", {}).get("PowerRegulator") == "OSControl":
            ILO["power_regulator_pending"] = "OSControl"  # active after reboot
            return Response(200)
        return Response(400, NOT_WRITABLE)


def redfish_client(**kwargs):
    return Client(**kwargs)


class RetriesExhaustedError(Exception):
    """Like the real library: raised without a message, cause chained."""


def unreachable():
    try:
        raise ConnectionError("Max retries exceeded (No route to host)")
    except ConnectionError as cause:
        try:
            raise RetriesExhaustedError() from cause
        except RetriesExhaustedError as err:
            return err
