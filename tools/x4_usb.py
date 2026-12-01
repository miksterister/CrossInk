"""CrossInk USB serial file transfer (src/network/UsbSerialFileTransfer.cpp), client side.

Frame: b"CMND" + subcommand + u16 LE path length + path. The X4 must be on Home
(otherwise every command answers ERR:not_on_home). Log lines share the port, so
replies are found by prefix. Needs pyserial (not stdlib), imported lazily.
"""

import glob
import struct
import time
import zlib

ACK = b"\x06"
CHUNK = 256   # firmware acks every 256-byte chunk of a write


class UsbError(OSError):
    pass


def find_port() -> str:
    ports = sorted(glob.glob("/dev/cu.usbmodem*"))
    if not ports:
        raise UsbError("no X4 on USB (no /dev/cu.usbmodem*)")
    return ports[0]


class X4Usb:
    def __init__(self, port: str | None = None, ser=None):
        if ser is None:
            import serial   # pyserial
            ser = serial.Serial(port or find_port(), 115200, timeout=0.2)
            time.sleep(0.5)
            ser.reset_input_buffer()
        self.s = ser

    def close(self):
        self.s.close()

    def _cmd(self, sub: bytes, path: str, extra: bytes = b""):
        p = path.encode()
        self.s.write(b"CMND" + sub + struct.pack("<H", len(p)) + p + extra)

    def _reply(self, timeout=15) -> str:
        end, buf = time.time() + timeout, b""
        while time.time() < end:
            b = self.s.read(1)
            if b == b"\n":
                line, buf = buf.strip(), b""
                if line.startswith((b"OK", b"ERR", b"READY")):
                    return line.decode(errors="replace")
            elif b:
                buf += b
        raise UsbError("X4 did not answer (is it on the Home screen?)")

    def _exact(self, n: int, timeout=30) -> bytes:
        end, out = time.time() + timeout, b""
        while len(out) < n:
            if time.time() > end:
                raise UsbError(f"short read {len(out)}/{n}")
            out += self.s.read(n - len(out))
        return out

    def _ack(self, timeout=45):
        end = time.time() + timeout
        while time.time() < end:
            b = self.s.read(1)
            if b == ACK:
                return
            if b == b"E":   # an ERR line instead of an ack
                raise UsbError("X4: E" + self.s.readline().decode(errors="replace").strip())
        raise UsbError("X4 stopped acking a write")

    def read(self, path: str) -> bytes | None:
        """File bytes, or None if it does not exist."""
        self._cmd(b"T", path)
        r = self._reply()
        if r == "ERR:fopen":
            return None
        if r != "READY":
            raise UsbError(f"read {path}: {r}")
        size = struct.unpack("<I", self._exact(4))[0]
        data = self._exact(size)
        if struct.unpack("<I", self._exact(4))[0] != zlib.crc32(data) & 0xFFFFFFFF:
            raise UsbError(f"read {path}: crc mismatch")
        return data

    def remove(self, path: str):
        """Delete a file; a missing file is fine."""
        self._cmd(b"R", path)
        r = self._reply()
        if r not in ("OK", "ERR:not_found"):
            raise UsbError(f"remove {path}: {r}")

    def mkdir(self, path: str):
        self._cmd(b"K", path)
        r = self._reply()
        if r != "OK":
            raise UsbError(f"mkdir {path}: {r}")

    def set_clock(self, epoch: int) -> str:
        """Hand the X4 the Mac's time ('C', epoch as decimal text). Returns the
        reply: "OK", "ERR:clock_rejected" (its clock is already ahead) or
        "ERR:unknown_cmd" (firmware without the dated deck). Never raises on ERR."""
        self._cmd(b"C", str(int(epoch)))
        return self._reply()

    def write(self, path: str, data: bytes):
        self._cmd(b"W", path, struct.pack("<I", len(data)))
        r = self._reply()
        if r != "READY":
            raise UsbError(f"write {path}: {r}")
        for at in range(0, len(data), CHUNK):
            self.s.write(data[at:at + CHUNK])
            self._ack()   # after the last chunk this is the "saved" ack
        self.s.write(struct.pack("<I", zlib.crc32(data) & 0xFFFFFFFF))
        r = self._reply()
        if r != "OK":
            raise UsbError(f"write {path}: {r}")
