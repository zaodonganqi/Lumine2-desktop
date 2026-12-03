"""Bridge the app's framed inference stream over an authenticated libp2p stream."""

from ipaddress import IPv4Address
import json
import logging
import sys

from libp2p import new_host
from libp2p.crypto.ed25519 import create_new_key_pair
from libp2p.custom_types import TProtocol
from libp2p.peer.peerinfo import info_from_p2p_addr
from multiaddr import Multiaddr
import trio

from lan_transport import local_address, local_interfaces


STREAM_PROTOCOL = TProtocol("/lumine2/lan/1")
LINKS = ("quic", "tcp")
CHUNK_SIZE = 64 * 1024


def address(host, port, link):
    endpoint = f"/udp/{port}/quic-v1" if link == "quic" else f"/tcp/{port}"
    return Multiaddr(f"/ip4/{host}{endpoint}")


def report(**info):
    print("LUMINE_PEER " + json.dumps(info, separators=(",", ":")), flush=True)


async def close_stream(stream):
    with trio.move_on_after(1, shield=True):
        try:
            await stream.close()
        except Exception:
            pass


async def bridge(local, stream):
    """Pass the same JPEG and metadata bytes in both directions."""
    async with local, trio.open_nursery() as nursery:
        async def copy(receive, send):
            try:
                while chunk := await receive(CHUNK_SIZE):
                    await send(chunk)
            except Exception as exc:
                logging.debug("LAN stream ended: %s", exc)
            finally:
                nursery.cancel_scope.cancel()

        nursery.start_soon(copy, local.receive_some, stream.write)
        nursery.start_soon(copy, stream.read, local.send_all)


async def serve(host_ip, port, app_port):
    interfaces = local_interfaces()
    identity = create_new_key_pair()

    async def accept(stream):
        try:
            remote = stream.get_remote_address()
            if not remote or not local_address(remote[0], interfaces):
                return
            with trio.fail_after(1):
                local = await trio.open_tcp_stream("127.0.0.1", app_port)
            await bridge(local, stream)
        except (OSError, trio.TooSlowError):
            pass
        finally:
            await close_stream(stream)

    failures = []
    for candidates in (LINKS, ("tcp",), ("quic",)):
        listeners = [address(host_ip, port, link) for link in candidates]
        ready = False
        try:
            host = new_host(key_pair=identity, listen_addrs=listeners, enable_upnp=False)
            host.set_stream_handler(STREAM_PROTOCOL, accept)
            async with host.run(listen_addrs=listeners):
                addresses = [str(addr) for addr in host.get_transport_addrs()]
                links = [link for link in candidates if any(
                    ("/quic-v1" if link == "quic" else f"/tcp/{port}") in addr for addr in addresses
                )]
                if not links:
                    raise OSError("No libp2p listener became available")
                report(peer_id=host.get_id().to_string(), links=links)
                ready = True
                # The parent owns this process's lifetime through stdin.
                await trio.to_thread.run_sync(sys.stdin.buffer.read, 1, abandon_on_cancel=True)
                return
        except Exception as exc:
            if ready:
                raise
            failures.append(f"{','.join(candidates)}: {exc}")
    raise OSError("; ".join(failures))


async def dial(host_ip, port, peer_id, links):
    failures = []
    for link in links:
        if link not in LINKS:
            continue
        remote = info_from_p2p_addr(address(host_ip, port, link).encapsulate(f"/p2p/{peer_id}"))
        host = new_host(key_pair=create_new_key_pair(), enable_quic=link == "quic", enable_upnp=False)
        connected = False
        try:
            async with host.run(listen_addrs=[]):
                with trio.fail_after(2.5):
                    await host.connect(remote)
                    stream = await host.new_stream(remote.peer_id, [STREAM_PROTOCOL])
                connected = True
                try:
                    listener, = await trio.open_tcp_listeners(0, host="127.0.0.1")
                    async with listener:
                        report(port=listener.socket.getsockname()[1], link=link)
                        with trio.fail_after(3):
                            local = await listener.accept()
                    await bridge(local, stream)
                finally:
                    await close_stream(stream)
                return
        except Exception as exc:
            if connected:
                raise
            failures.append(f"{link}: {exc}")
    raise OSError("; ".join(failures) or "No compatible direct address")


def main():
    # The parent reports connection failures from the helper's structured status.
    logging.getLogger("libp2p").setLevel(logging.CRITICAL)
    try:
        match sys.argv[1:]:
            case ["serve", host, port, app_port]:
                trio.run(serve, str(IPv4Address(host)), int(port), int(app_port))
            case ["dial", host, port, peer_id, links]:
                trio.run(dial, str(IPv4Address(host)), int(port), peer_id, links.split(","))
            case _:
                raise ValueError("Expected a serve or dial operation")
    except Exception as exc:
        report(error=str(exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
