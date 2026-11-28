"""A very small PostgreSQL client for the lab: the simple query protocol over a plain socket, standard library only.

It exists so the page can run in a container that has Python and nothing else (no psql, no driver). It speaks to a lab
database that uses trust authentication; any other authentication request is refused rather than guessed at. Output
mirrors `psql -At`: one line per row, fields joined by `|`, NULL as an empty field, only the rows of statements that
return rows. An error from the server stops the call with its message.
"""
from __future__ import annotations

import socket
import struct


class PgError(Exception):
    pass


def _read(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise PgError("connection closed by the server")
        buf += chunk
    return buf


def _message(sock: socket.socket) -> tuple[bytes, bytes]:
    kind = _read(sock, 1)
    (length,) = struct.unpack("!i", _read(sock, 4))
    return kind, _read(sock, length - 4)


def _error_text(body: bytes) -> str:
    fields = {}
    for part in body.split(b"\x00"):
        if part:
            fields[part[:1]] = part[1:].decode("utf-8", "replace")
    return fields.get(b"M", "unknown error") + (f" ({fields[b'C']})" if b"C" in fields else "")


def query(host: str, port: int, user: str, database: str, sql: str, *, timeout: int = 180) -> str:
    with socket.create_connection((host, port), timeout=timeout) as sock:
        params = b"user\x00" + user.encode() + b"\x00database\x00" + database.encode() + b"\x00\x00"
        sock.sendall(struct.pack("!ii", 8 + len(params), 196608) + params)
        while True:
            kind, body = _message(sock)
            if kind == b"R":
                (code,) = struct.unpack("!i", body[:4])
                if code != 0:
                    raise PgError(f"the server asked for authentication method {code}; the lab database is expected to use trust")
            elif kind == b"E":
                raise PgError(_error_text(body))
            elif kind == b"Z":
                break
        data = sql.encode("utf-8") + b"\x00"
        sock.sendall(b"Q" + struct.pack("!i", 4 + len(data)) + data)
        lines, error = [], None
        while True:
            kind, body = _message(sock)
            if kind == b"D":
                (count,) = struct.unpack("!h", body[:2])
                pos, row = 2, []
                for _ in range(count):
                    (size,) = struct.unpack("!i", body[pos:pos + 4])
                    pos += 4
                    if size == -1:
                        row.append("")
                    else:
                        row.append(body[pos:pos + size].decode("utf-8"))
                        pos += size
                lines.append("|".join(row))
            elif kind == b"E":
                error = _error_text(body)
            elif kind == b"Z":
                break
        sock.sendall(b"X" + struct.pack("!i", 4))
    if error:
        raise PgError(error)
    return "".join(line + "\n" for line in lines)
