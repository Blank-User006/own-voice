"""Start the app:  python run.py   then open http://localhost:8000

To use it from a phone on the same home Wi-Fi, start it like this instead (PowerShell):
    $env:OWNVOICE_HOST="0.0.0.0"
    python run.py
It then prints the address to open on the phone. Only devices on your home network can reach it.
"""
import os
import socket

import uvicorn


def lan_address() -> str | None:
    """This computer's address on the home network (nothing is sent anywhere)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.0.1", 9))
            return s.getsockname()[0]
    except OSError:
        return None


if __name__ == "__main__":
    host = os.environ.get("OWNVOICE_HOST", "127.0.0.1")   # only this computer, unless you change it
    port = int(os.environ.get("OWNVOICE_PORT", "8000"))
    print(f"\n  On this computer:  http://localhost:{port}")
    if host != "127.0.0.1":
        ip = lan_address()
        if ip:
            print(f"  On your phone (same Wi-Fi):  http://{ip}:{port}")
    print()
    uvicorn.run(
        "server.app:app",
        host=host,
        port=port,
        proxy_headers=True,          # trusts https info only from a tunnel running on this same computer
        forwarded_allow_ips="127.0.0.1",
        access_log=False,            # the page addresses aren't needed in the window
    )
