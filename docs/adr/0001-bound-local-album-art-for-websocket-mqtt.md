# Bound local album art payloads for WebSocket MQTT

Because `paho-mqtt`'s `_WebsocketWrapper._send_impl` returns `0` on partial socket writes and `_packet_write` breaks without re-queueing the popped packet ([eclipse-paho/paho.mqtt.python#887](https://github.com/eclipse-paho/paho.mqtt.python/issues/887)), any WebSocket publish larger than a single non-blocking `send()` buffer (~75–80 KB on a cold `ws://` socket, 16 KiB over TLS) is silently dropped and stalls until `aiomqtt` times out. `ha-tux` therefore decodes local `file://` MPRIS album art with Pillow, downscales it to at most 256 px per side, and transcodes it to lossy WebP within a 15 KB data-URL ceiling—dropping the image with a warning if it cannot be decoded or still exceeds that budget.

## Considered Options

- **Publish raw local files or larger sizes (e.g. 400 px PNG):** Firefox's MPRIS handler exports 32-bit RGBA PNGs that reach 120–188 KB as base64 data URLs, reliably triggering the `paho-mqtt` partial-write drop on every fresh WebSocket connection.
- **Keep original encoding for smaller files and only transcode above the ceiling:** Avoided to keep a single predictable code path and stay below the 16 KiB TLS `SSL_write` limit as well as plain WebSocket `SO_SNDBUF`.
- **Replace `paho-mqtt` / `aiomqtt`:** `aiomqtt` 2.5.1 is already the latest stable release; `3.0.0a1` is an unready alpha with breaking API changes.

## Consequences

- Local album art adds `pillow` as a runtime dependency and converts local images to lossy WebP at up to 256 px and 15,360 bytes.
- Once upstream `paho-mqtt` fixes partial WebSocket writes, the 15 KB byte ceiling can be relaxed or removed without changing callers.
