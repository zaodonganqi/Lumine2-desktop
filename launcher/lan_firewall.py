"""Windows inbound rules scoped to the model executable and the local subnet."""

import hashlib
import os
from pathlib import Path
import subprocess

from lan_transport import DISCOVERY_PORT, peer_port_for


def configure_lan_firewall(python, http_port=None, *, peer_port=None):
    program = str(python.resolve())
    install = hashlib.sha256(os.path.normcase(program).encode()).hexdigest()[:12]
    netsh = Path(os.environ["SystemRoot"]) / "System32" / "netsh.exe"
    for protocol in ("TCP", "UDP"):
        name = f"Lumine2 LAN {install} {protocol}"
        common = [str(netsh), "advfirewall", "firewall"]
        scope = [f"name={name}", "dir=in", f"program={program}", f"protocol={protocol}"]
        try:
            subprocess.run([*common, "delete", "rule", *scope], capture_output=True, timeout=5,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            if http_port is None:
                continue
            base_port = http_port if protocol == "TCP" else DISCOVERY_PORT
            direct = peer_port_for(http_port) if peer_port is None else peer_port
            port = ",".join(str(p) for p in (base_port, direct) if p)
            result = subprocess.run(
                [*common, "add", "rule", *scope, f"localport={port}",
                 "action=allow", "remoteip=LocalSubnet", "profile=any", "enable=yes"],
                capture_output=True, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode:
                print(f"[LAN] Windows Firewall rule could not be enabled for {protocol} ({result.returncode})", flush=True)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"[LAN] Windows Firewall rule could not be managed: {exc}", flush=True)
