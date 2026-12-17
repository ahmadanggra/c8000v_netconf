#!/usr/bin/env python3
"""Configure IOS-XE devices from hosts.yml over NETCONF using the candidate datastore.

Workflow per device:
    lock running > lock candidate > edit-config candidate > commit > unlock candidate & running
"""
import ipaddress
import re
import sys
from pathlib import Path

import yaml
from ncclient import manager
from ncclient.operations import RPCError

HOSTS_FILE = Path(__file__).parent / "hosts.yml"

NATIVE_NS = "http://cisco.com/ns/yang/Cisco-IOS-XE-native"
OSPF_NS = "http://cisco.com/ns/yang/Cisco-IOS-XE-ospf"

# Short interface prefix -> IOS-XE native model list name
IFACE_TYPES = {
    "gi": "GigabitEthernet",
    "gigabitethernet": "GigabitEthernet",
    "te": "TenGigabitEthernet",
    "tengigabitethernet": "TenGigabitEthernet",
    "lo": "Loopback",
    "loopback": "Loopback",
}


def split_iface(name: str) -> tuple[str, str]:
    """'Gi2' -> ('GigabitEthernet', '2'), 'lo0' -> ('Loopback', '0')."""
    m = re.match(r"^([A-Za-z]+)\s*([\d/.:]+)$", name)
    if not m or m.group(1).lower() not in IFACE_TYPES:
        raise ValueError(f"Unsupported interface name: {name}")
    return IFACE_TYPES[m.group(1).lower()], m.group(2)


def interface_xml(iface: dict) -> str:
    itype, inum = split_iface(iface["name"])
    net = ipaddress.ip_interface(iface["ip_address"])
    return f"""
      <{itype}>
        <name>{inum}</name>
        <ip>
          <address>
            <primary>
              <address>{net.ip}</address>
              <mask>{net.netmask}</mask>
            </primary>
          </address>
        </ip>
        <shutdown xmlns:nc="urn:ietf:params:xml:ns:netconf:base:1.0" nc:operation="remove"/>
      </{itype}>"""


def ospf_xml(ospf: dict) -> str:
    networks = ""
    for n in ospf.get("networks", []):
        net = ipaddress.ip_network(n["network"])
        networks += f"""
            <network>
              <ip>{net.network_address}</ip>
              <wildcard>{net.hostmask}</wildcard>
              <area>{n['area']}</area>
            </network>"""
    passive = ""
    for p in ospf.get("passive_interfaces", []):
        itype, inum = split_iface(p)
        passive += f"<interface>{itype}{inum}</interface>"
    if passive:
        passive = f"<passive-interface>{passive}</passive-interface>"
    return f"""
    <router>
      <router-ospf xmlns="{OSPF_NS}">
        <ospf>
          <process-id>
            <id>{ospf['process_id']}</id>{networks}
            {passive}
          </process-id>
        </ospf>
      </router-ospf>
    </router>"""


def build_config(host: dict) -> str:
    interfaces = "".join(interface_xml(i) for i in host.get("interfaces", []))
    ospf = ospf_xml(host["ospf"]) if host.get("ospf") else ""
    return f"""
<config>
  <native xmlns="{NATIVE_NS}">
    <interface>{interfaces}
    </interface>{ospf}
  </native>
</config>"""


def configure(name: str, host: dict) -> None:
    config = build_config(host)
    print(f"[{name}] connecting to {host['ip_address']}:830")
    with manager.connect(
        host=host["ip_address"],
        port=host.get("port", 830),
        username=host["username"],
        password=host["password"],
        hostkey_verify=False,
        device_params={"name": "iosxe"},
        timeout=120,
    ) as m:
        if ":candidate" not in " ".join(m.server_capabilities):
            raise RuntimeError("candidate datastore not enabled (netconf-yang feature candidate-datastore)")

        locked = []
        try:
            for ds in ("running", "candidate"):
                print(f"[{name}] lock {ds}")
                m.lock(target=ds)
                locked.append(ds)

            m.discard_changes()  # start from a clean candidate
            print(f"[{name}] edit-config candidate")
            m.edit_config(target="candidate", config=config)
            print(f"[{name}] commit")
            m.commit()
        except RPCError:
            if "candidate" in locked:
                m.discard_changes()
            raise
        finally:
            for ds in reversed(locked):  # candidate first, then running
                print(f"[{name}] unlock {ds}")
                m.unlock(target=ds)
    print(f"[{name}] done")


def main() -> int:
    hosts = yaml.safe_load(HOSTS_FILE.read_text())
    failed = []
    for name, host in hosts.items():
        try:
            configure(name, host)
        except Exception as e:  # keep going with other hosts
            print(f"[{name}] FAILED: {e}", file=sys.stderr)
            failed.append(name)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
