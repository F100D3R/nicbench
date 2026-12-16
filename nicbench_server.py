#!/usr/bin/env python3
"""UDP-ответчик для nicbench.

Отвечает только пакетам с верным токеном и не больше, чем --reply-size
(по умолчанию 480 байт). Чужие пакеты молча отбрасываются.

Запуск: python3 nicbench_server.py --token-file token
"""

from __future__ import annotations

import argparse
import hmac
import socket
import struct
import sys
import time

MAGIC = b"CS2P"
HEADER = struct.Struct("!4s8sIQB")


def load_token(args: argparse.Namespace) -> bytes:
    if args.token:
        raw = args.token.strip()
    else:
        try:
            raw = open(args.token_file, encoding="ascii").read().strip()
        except OSError as exc:
            sys.exit(f"не удалось прочитать токен {args.token_file}: {exc}")
    try:
        token = bytes.fromhex(raw)
    except ValueError:
        sys.exit("токен должен быть hex-строкой")
    if len(token) != 8:
        sys.exit("токен должен быть 8 байт (16 hex-символов)")
    return token


def main() -> None:
    parser = argparse.ArgumentParser(description="UDP-ответчик nicbench")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=39450)
    parser.add_argument("--token", help="16 hex-символов")
    parser.add_argument("--token-file", help="файл с hex-токеном")
    parser.add_argument("--reply-size", type=int, default=480)
    parser.add_argument("--max-pps", type=int, default=1000)
    args = parser.parse_args()

    if bool(args.token) == bool(args.token_file):
        parser.error("нужен ровно один из --token и --token-file")
    if not 25 <= args.reply_size <= 1200:
        parser.error("--reply-size должен быть от 25 до 1200")
    token = load_token(args)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind((args.host, args.port))
    except OSError as exc:
        sys.exit(f"не удалось занять {args.host}:{args.port}: {exc}")
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)

    print(
        f"слушаю udp {args.host}:{args.port}, ответ {args.reply_size} байт, "
        f"потолок {args.max_pps} pps",
        flush=True,
    )

    windows: dict[str, tuple[float, int]] = {}
    seen: set[str] = set()
    replies = 0

    while True:
        try:
            data, addr = sock.recvfrom(2048)
        except OSError:
            continue
        if len(data) < HEADER.size or data[:4] != MAGIC:
            continue
        if not hmac.compare_digest(data[4:12], token):
            continue

        ip = addr[0]
        now = time.monotonic()
        start, count = windows.get(ip, (now, 0))
        if now - start >= 1.0:
            start, count = now, 0
        count += 1
        windows[ip] = (start, count)
        if len(windows) > 2048:
            windows.clear()
            windows[ip] = (start, count)
        if count > args.max_pps:
            continue

        if ip not in seen:
            seen.add(ip)
            print(f"клиент {ip}", flush=True)

        if len(data) < args.reply_size:
            reply = data + bytes(args.reply_size - len(data))
        else:
            reply = data[: args.reply_size]
        try:
            sock.sendto(reply, addr)
        except OSError:
            continue
        replies += 1
        if replies % 5000 == 0:
            print(f"ответов {replies}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("стоп", flush=True)
