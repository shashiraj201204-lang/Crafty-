"""
udp_engine.py - Isolated per-slot UDP Craftland session engine (no global socket monkeypatch).
Provides clean callbacks for JOIN (CMD 99/176/849), MATCH END (CMD 103), IDLE WATCHDOG,
MAX MATCH DURATION, and safe socket cleanup without Bad File Descriptor errors.
"""

import asyncio
import math
import secrets
import socket
import struct
import time

from RishuxImp import (
    HANDSHAKE_STEP_DELAY,
    PING_TICK_BASE,
    PRESET_53,
    PRESET_73,
    UDP_CLIENT_VERSION,
)
from RishuXMaJor import (
    _udp_unpad,
    build_pkt,
    decode_header,
    pkt_ack,
    pkt_auth447,
    pkt_auth448,
    pkt_hello,
    pkt_ping,
    read_varint,
    resolve_host_cloudflare,
    run_join_flow,
    udp_decrypt_body,
    varint,
)

MOVE_HZ = 10.0
MOVE_SPEED = 1000
_IDLE_FACE_X, _IDLE_FACE_Z = -0.6223, 0.7829


def _zz_decode(v):
    return (v >> 1) ^ -(v & 1)


def _zz_encode(n):
    n = int(n)
    return varint(((n << 1) ^ (n >> 63)) & ((1 << 64) - 1))


def _f32_bits(v):
    return struct.unpack("<I", struct.pack("<f", float(v)))[0]


def parse_addr(s):
    if not s:
        return None, None
    s = str(s).strip()
    if ":" in s:
        h, p = s.rsplit(":", 1)
        try:
            return h, int(p)
        except ValueError:
            return h, None
    return s, None


def parse_server_pos(h, pkt, key):
    if h["cmd"] != 2001:
        return None
    off = h["header_len"] + h.get("extra", 0)
    body = pkt[off : off + h["length"]]
    if h["flags"] & 1:
        if key is None:
            return None
        body = _udp_unpad(udp_decrypt_body(body, key)) or b""
    if len(body) < 9 or body[0] != 0 or not 1 <= body[1] <= 8 or not 1 <= body[2] <= 32:
        return None
    try:
        x, i = read_varint(body, 3)
        y, i = read_varint(body, i)
        z, i = read_varint(body, i)
    except IndexError:
        return None
    return {
        "x": _zz_decode(x),
        "y": _zz_decode(y),
        "z": _zz_decode(z),
        "slot": body[2],
        "team": body[1],
    }


def build_move_body(x, y, z, dx, dz, net_tick=0, first_packet=False):
    mag = (dx * dx + dz * dz) ** 0.5
    ux, uz = (1.0, 0.0) if mag < 1e-6 else (dx / mag, dz / mag)
    step = MOVE_SPEED / MOVE_HZ
    vel_x = int(round(dx * step))
    vel_z = int(round(dz * step))
    vel_y = 0
    stick_a = int(abs(ux) * 200)
    stick_b = int(abs(uz) * 200)
    state, pose = 0, 2
    face_x, face_z = ux, uz
    if first_packet:
        vel_y = 711
        state = 1
        pose = 0
    fmag = (face_x * face_x + face_z * face_z) ** 0.5
    if fmag < 1e-6:
        face_x, face_z = _IDLE_FACE_X, _IDLE_FACE_Z
    else:
        face_x /= fmag
        face_z /= fmag
    return b"".join((
        _zz_encode(x), _zz_encode(y), _zz_encode(z),
        varint(stick_a), varint(0), varint(stick_b),
        varint(stick_a), varint(stick_b),
        _zz_encode(vel_x), _zz_encode(vel_y), _zz_encode(vel_z),
        varint(state), varint(pose),
        varint(_f32_bits(face_x)), varint(_f32_bits(0.0)), varint(_f32_bits(face_z)),
        varint(0), varint(0), varint(net_tick & 0x7F),
        varint(0), varint(0), varint(0),
    ))


def build_move_packet(x, y, z, dx, dz, entity_id, counter_ms, key, mask, net_tick=0, first_packet=False):
    msg_key = 100 + secrets.randbelow(10)
    body = build_move_body(x, y, z, dx, dz, net_tick=net_tick, first_packet=first_packet)
    content = varint(entity_id) + body + varint(int(counter_ms) & 0xFFFFFFFF)
    return build_pkt(
        2001, content, key, mask,
        reliable=False, order_id=0, send_option=0, flags=0, msg_key=msg_key, extra=b"",
    )


async def udp_session(
    host,
    port,
    key_hex,
    token,
    player_id,
    match_id,
    mask,
    *,
    extra448=None,
    mode_override=None,
    variant53=True,
    stop_event=None,
    idle_timeout=15.0,
    join_timeout=25.0,
    max_duration=45.0,
    on_join=None,
    on_end=None,
    on_debug=None,
):
    """
    Run one isolated Craftland UDP session and return a dict:
      {"joined": bool, "end_reason": str, "duration": float, "cmd103": bool}
    """
    t_start = time.time()
    try:
        key = bytes.fromhex(key_hex)
    except Exception:
        return {"joined": False, "end_reason": "BAD_UDP_KEY", "duration": 0.0, "cmd103": False}
    if len(key) != 16:
        return {"joined": False, "end_reason": "BAD_UDP_KEY_LEN", "duration": 0.0, "cmd103": False}

    resolved = await resolve_host_cloudflare(host)
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setblocking(False)
    try:
        sock.bind(("0.0.0.0", 0))
    except OSError:
        pass
    try:
        sock.connect((resolved, int(port)))
    except OSError as exc:
        try:
            sock.close()
        except OSError:
            pass
        return {"joined": False, "end_reason": f"UDP_CONNECT_ERR:{exc}", "duration": 0.0, "cmd103": False}

    st = {
        "recv": 0,
        "spawn": {},
        "entity": None,
        "spawn_known": asyncio.Event(),
        "recv_q": asyncio.Queue(maxsize=2000),
        "stop_local": asyncio.Event(),
        "ack_next": 0,
        "ack_sent": 0,
        "recv_orders": set(),
        "t0": t_start,
        "joined": asyncio.Event(),
        "cmd103": False,
        "end_reason": "ENDED",
        "last_traffic": time.time(),
        "sock_closed": False,
    }

    suffix = str(10000 + secrets.randbelow(90000))
    hello = pkt_hello(str(player_id), suffix, key, mask)
    a447 = pkt_auth447(token, key, mask, order_id=0) if not variant53 else None

    kw = dict(PRESET_53 if variant53 else PRESET_73)
    kw.update({k: v for k, v in (extra448 or {}).items() if k != "hot_update_url"})
    if mode_override is not None:
        kw["mode_id"] = mode_override

    a448 = pkt_auth448(
        token, key, mask, player_id, match_id,
        UDP_CLIENT_VERSION, order_id=(2 if variant53 else 1), **kw,
    )

    async def send(pkt, _label=""):
        if st["sock_closed"] or st["stop_local"].is_set():
            return False
        try:
            await loop.sock_sendall(sock, pkt)
            return True
        except OSError:
            return False

    def note_order(h):
        oid = h.get("orderId")
        if oid is None or h["cmd"] == 2:
            return
        st["recv_orders"].add(oid)
        while st["ack_next"] in st["recv_orders"]:
            st["ack_next"] += 1

    move_task_holder = [None]

    async def movement_task(spawn, ent_id):
        n = math.hypot(_IDLE_FACE_X, _IDLE_FACE_Z) or 1.0
        dx, dz = _IDLE_FACE_X / n, _IDLE_FACE_Z / n
        px, py, pz = float(spawn["x"]), float(spawn["y"]), float(spawn["z"])
        step = MOVE_SPEED / MOVE_HZ
        interval = 1.0 / MOVE_HZ
        net_tick = 0
        first = True
        next_t = time.time()
        while not st["stop_local"].is_set():
            if stop_event and stop_event.is_set():
                break
            px += dx * step
            pz += dz * step
            counter = int((time.time() - st["t0"]) * 1000)
            net_tick = (net_tick + 1) & 0x7F
            pkt = build_move_packet(px, py, pz, dx, dz, ent_id, counter, key, mask, net_tick=net_tick, first_packet=first)
            first = False
            if not await send(pkt):
                break
            next_t += interval
            w = next_t - time.time()
            if w > 0:
                await asyncio.sleep(w)

    async def handle(pkt, _label=""):
        st["last_traffic"] = time.time()
        h = decode_header(pkt, key, mask)
        if not h:
            return None
        cmd = h["cmd"]
        oid = h.get("orderId")
        if on_debug:
            on_debug(f"udp cmd={cmd} len={h['length']}")

        dup = oid is not None and cmd != 2 and oid in st["recv_orders"]
        note_order(h)
        if oid is not None and cmd != 2 and (h.get("sendOption") == 2 or (h["flags"] & 1)):
            if st["ack_next"] > st["ack_sent"] or dup:
                st["ack_sent"] = st["ack_next"]
                await send(pkt_ack(st["ack_next"], key, mask, "regular"))

        if cmd == 1:
            await send(pkt_ack(1, key, mask, "short"))
        elif cmd in (99, 176, 849) and not st["joined"].is_set():
            st["joined"].set()
            if on_join:
                try:
                    on_join(cmd)
                except Exception:
                    pass
        elif cmd == 103:
            st["cmd103"] = True
            st["end_reason"] = "CMD_103"
            st["stop_local"].set()
        elif cmd == 4:
            st["end_reason"] = "SERVER_CLOSE_CMD4"
            st["stop_local"].set()
        elif cmd == 2001:
            sp = parse_server_pos(h, pkt, key)
            if sp and not st["spawn_known"].is_set():
                st["spawn"] = dict(sp)
                st["entity"] = (sp["team"] << 24) | sp["slot"]
                st["spawn_known"].set()
                if move_task_holder[0] is None:
                    move_task_holder[0] = asyncio.create_task(movement_task(dict(sp), st["entity"]))
        return cmd

    async def recv_loop():
        while not st["stop_local"].is_set() and not st["sock_closed"]:
            if stop_event and stop_event.is_set():
                st["end_reason"] = "STOPPED"
                st["stop_local"].set()
                break
            try:
                pkt, _ = await asyncio.wait_for(loop.sock_recvfrom(sock, 65536), timeout=0.4)
            except asyncio.TimeoutError:
                continue
            except OSError:
                break
            st["recv"] += 1
            st["last_traffic"] = time.time()
            try:
                st["recv_q"].put_nowait(pkt)
            except asyncio.QueueFull:
                pass

    async def consume_loop():
        while not st["stop_local"].is_set():
            try:
                pkt = await asyncio.wait_for(st["recv_q"].get(), timeout=0.25)
            except asyncio.TimeoutError:
                continue
            try:
                await handle(pkt)
            except Exception:
                pass

    async def ping_loop():
        ping_t0 = time.time()
        while not st["stop_local"].is_set():
            if stop_event and stop_event.is_set():
                break
            el_ms = int((time.time() - ping_t0) * 1000)
            tick = (PING_TICK_BASE - 2 * el_ms) & 0xFFFFFFFF
            if not await send(pkt_ping(tick, key, mask)):
                break
            await asyncio.sleep(1.0)

    recv_task = asyncio.create_task(recv_loop())
    consume_task = None
    ping_task = None

    try:
        if variant53:
            ok_join = await run_join_flow(
                hello, send, st["recv_q"], handle,
                player_id, match_id, key, mask,
                hello_timeout=3.0, join_timeout=6.0,
            )
            if not ok_join:
                return {"joined": False, "end_reason": "JOIN_HANDSHAKE_FAILED", "duration": round(time.time() - t_start, 2), "cmd103": False}
            await send(pkt_ping(PING_TICK_BASE & 0xFFFFFFFF, key, mask))
        else:
            await send(hello)
            if a447:
                await send(a447)

        await send(a448)
        ping_task = asyncio.create_task(ping_loop())
        consume_task = asyncio.create_task(consume_loop())

        # Wait for match join confirmation
        try:
            await asyncio.wait_for(st["joined"].wait(), timeout=join_timeout)
        except asyncio.TimeoutError:
            st["end_reason"] = "JOIN_TIMEOUT"
            st["stop_local"].set()

        # Monitor until CMD 103, idle watchdog, max duration, or stop
        while not st["stop_local"].is_set():
            if stop_event and stop_event.is_set():
                st["end_reason"] = "STOPPED"
                st["stop_local"].set()
                break
            now = time.time()
            if idle_timeout > 0 and (now - st["last_traffic"]) >= idle_timeout:
                st["end_reason"] = f"IDLE_TIMEOUT_{int(idle_timeout)}S"
                st["stop_local"].set()
                break
            if max_duration > 0 and (now - t_start) >= max_duration:
                st["end_reason"] = f"MAX_DURATION_{int(max_duration)}S"
                st["stop_local"].set()
                break
            await asyncio.sleep(0.35)

    finally:
        st["stop_local"].set()
        tasks = [t for t in (recv_task, consume_task, ping_task, move_task_holder[0]) if t and not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        st["sock_closed"] = True
        try:
            sock.close()
        except OSError:
            pass

    res = {
        "joined": st["joined"].is_set(),
        "end_reason": st["end_reason"],
        "duration": round(time.time() - t_start, 2),
        "cmd103": st["cmd103"],
    }
    if on_end:
        try:
            on_end(res)
        except Exception:
            pass
    return res
