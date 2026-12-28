
import socket
import struct
import time
import os
import sys
import signal

# Configuration
MDNS_GROUP = "224.0.0.251"
MDNS_PORT = 5353
CHECK_INTERVAL = 3
SERVICE_PORT = 80
CONFIG_PATH = os.path.expanduser("~/.mdns_hostname")

SERVICE_TYPE = "_http._tcp.local."


def get_local_ip():
    """Detect current network IPv4 address."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def get_hostname():
    """Read hostname configuration."""
    try:
        with open(CONFIG_PATH, "r") as f:
            name = f.read().strip().rstrip(".")

            if name:
                return name + "."
    except OSError:
        pass

    return "jks.server.local."


def encode_name(name):
    """Encode a DNS hostname."""
    result = b""

    for label in name.rstrip(".").split("."):
        encoded = label.encode("utf-8")
        result += bytes([len(encoded)]) + encoded

    return result + b"\x00"


def decode_name(data, offset):
    """Decode a DNS name, including compression pointers."""
    labels = []
    original_offset = None
    visited = set()

    while True:
        if offset >= len(data):
            raise ValueError("Invalid DNS packet")

        length = data[offset]

        if length == 0:
            offset += 1
            break

        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(data):
                raise ValueError("Invalid DNS pointer")

            pointer = ((length & 0x3F) << 8) | data[offset + 1]

            if pointer in visited:
                raise ValueError("DNS pointer loop")

            visited.add(pointer)

            if original_offset is None:
                original_offset = offset + 2

            offset = pointer
            continue

        offset += 1

        if offset + length > len(data):
            raise ValueError("Invalid DNS label")

        labels.append(
            data[offset:offset + length].decode("utf-8")
        )

        offset += length

    if original_offset is not None:
        offset = original_offset

    return ".".join(labels).lower() + ".", offset


def dns_record(name, record_type, record_data, ttl=120, unique=False):
    """Create a DNS resource record."""
    dns_class = 0x8001 if unique else 1

    return (
        encode_name(name)
        + struct.pack("!HHIH", record_type, dns_class, ttl, len(record_data))
        + record_data
    )


def create_records(hostname, ip, ttl=120):
    """Create mDNS service records."""

    instance = hostname.split(".")[0] + "." + SERVICE_TYPE

    # A record
    address_record = dns_record(
        hostname,
        1,
        socket.inet_aton(ip),
        ttl,
        unique=True
    )

    # PTR record
    ptr_record = dns_record(
        SERVICE_TYPE,
        12,
        encode_name(instance),
        ttl
    )

    # SRV record
    srv_data = struct.pack(
        "!HHH",
        0,
        0,
        SERVICE_PORT
    ) + encode_name(hostname)

    srv_record = dns_record(
        instance,
        33,
        srv_data,
        ttl,
        unique=True
    )

    # TXT record
    txt_data = b"\x06path=/"

    txt_record = dns_record(
        instance,
        16,
        txt_data,
        ttl,
        unique=True
    )

    # Service enumeration record
    enumeration_record = dns_record(
        "_services._dns-sd._udp.local.",
        12,
        encode_name(SERVICE_TYPE),
        ttl
    )

    return [
        ptr_record,
        srv_record,
        txt_record,
        address_record,
        enumeration_record
    ]


def create_packet(records):
    """Create an authoritative mDNS response."""
    header = struct.pack(
        "!HHHHHH",
        0,          # Transaction ID
        0x8400,     # Response + Authoritative Answer
        0,          # Questions
        len(records),
        0,
        0
    )

    return header + b"".join(records)


def create_socket(ip):
    """Create multicast UDP socket."""
    s = socket.socket(
        socket.AF_INET,
        socket.SOCK_DGRAM,
        socket.IPPROTO_UDP
    )

    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except (AttributeError, OSError):
        pass

    s.setsockopt(
        socket.IPPROTO_IP,
        socket.IP_MULTICAST_TTL,
        255
    )

    s.setsockopt(
        socket.IPPROTO_IP,
        socket.IP_MULTICAST_IF,
        socket.inet_aton(ip)
    )

    membership = struct.pack(
        "=4s4s",
        socket.inet_aton(MDNS_GROUP),
        socket.inet_aton(ip)
    )

    s.setsockopt(
        socket.IPPROTO_IP,
        socket.IP_ADD_MEMBERSHIP,
        membership
    )

    s.bind(("", MDNS_PORT))
    s.settimeout(1)

    return s


def send_announcement(s, hostname, ip, ttl=120):
    """Announce service records."""
    records = create_records(hostname, ip, ttl)
    packet = create_packet(records)

    s.sendto(
        packet,
        (MDNS_GROUP, MDNS_PORT)
    )


def should_respond(data, hostname):
    """Check whether a DNS query concerns our service."""
    try:
        if len(data) < 12:
            return False

        transaction_id, flags, qdcount = struct.unpack(
            "!HHH",
            data[:6]
        )

        # Only process queries
        if flags & 0x8000:
            return False

        offset = 12

        instance = hostname.split(".")[0] + "." + SERVICE_TYPE

        relevant_names = {
            hostname.lower(),
            SERVICE_TYPE.lower(),
            instance.lower(),
            "_services._dns-sd._udp.local."
        }

        for _ in range(qdcount):
            name, offset = decode_name(data, offset)

            if offset + 4 > len(data):
                return False

            qtype, qclass = struct.unpack(
                "!HH",
                data[offset:offset + 4]
            )

            offset += 4

            if name in relevant_names:
                return True

        return False

    except Exception:
        return False


def main():
    hostname = get_hostname()

    print("=" * 45)
    print("       Termux mDNS Advertiser")
    print("=" * 45)
    print(f"Hostname: {hostname}")
    print(f"Service: {SERVICE_TYPE}")
    print(f"Port: {SERVICE_PORT}")
    print()

    current_ip = None
    mdns_socket = None

    try:
        while True:
            new_ip = get_local_ip()

            # Network disconnected
            if not new_ip:
                if current_ip:
                    print("Network disconnected.")

                    if mdns_socket:
                        try:
                            send_announcement(
                                mdns_socket,
                                hostname,
                                current_ip,
                                ttl=0
                            )
                        except OSError:
                            pass

                        mdns_socket.close()

                    mdns_socket = None
                    current_ip = None

                time.sleep(CHECK_INTERVAL)
                continue

            # Network or IP changed
            if new_ip != current_ip:

                print(f"Detected IP: {new_ip}")

                if mdns_socket:
                    try:
                        send_announcement(
                            mdns_socket,
                            hostname,
                            current_ip,
                            ttl=0
                        )
                    except OSError:
                        pass

                    mdns_socket.close()

                mdns_socket = None
                current_ip = None

                try:
                    mdns_socket = create_socket(new_ip)
                    current_ip = new_ip

                    # Initial announcements
                    send_announcement(
                        mdns_socket,
                        hostname,
                        new_ip
                    )

                    time.sleep(1)

                    send_announcement(
                        mdns_socket,
                        hostname,
                        new_ip
                    )

                    print("mDNS service registered.")
                    print(f"Hostname: {hostname}")
                    print(f"Address: {new_ip}")
                    print("Listening for mDNS queries...")
                    print()

                except OSError as e:
                    print(f"Socket error: {e}", file=sys.stderr)

                    if mdns_socket:
                        mdns_socket.close()

                    mdns_socket = None
                    current_ip = None

            # Listen for DNS queries
            if mdns_socket:
                try:
                    data, address = mdns_socket.recvfrom(9000)

                    if should_respond(data, hostname):
                        records = create_records(
                            hostname,
                            current_ip
                        )

                        response = create_packet(records)

                        mdns_socket.sendto(
                            response,
                            (MDNS_GROUP, MDNS_PORT)
                        )

                except socket.timeout:
                    pass

                except OSError as e:
                    print(f"Network error: {e}", file=sys.stderr)

                    mdns_socket.close()
                    mdns_socket = None
                    current_ip = None

    except KeyboardInterrupt:
        print("\nStopping mDNS advertiser...")

    finally:
        if mdns_socket:
            try:
                send_announcement(
                    mdns_socket,
                    hostname,
                    current_ip,
                    ttl=0
                )
                mdns_socket.close()
            except OSError:
                pass

        print("mDNS advertiser stopped.")


if __name__ == "__main__":
    main()

