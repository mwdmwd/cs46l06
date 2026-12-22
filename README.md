# CS46L06

`cs46l06.py` controls the Apple USB-C headphone adapter via Linux hidraw.
Tested on the A2155 (`05ac:110a`, bcdDevice `26.50`).
Use `--list` to find the vendor interface and `-v` to show full reports.
Lower playback volume before switching to full gain.

## HID commands

Each 64-byte report contains a report ID (`01` out, `02` in), a one-byte opcode and three little-endian 16-bit fields for argument, status and payload length.
Payloads start at byte 8.
Replies echo the opcode and (usually) the argument.

Of the 64 opcodes from `0x00` through `0x3F`, 15 returned success (`0x0001`).
A dash denotes a zero argument and no payload.
The Apple commands and EQ names come from [AppleUSBAudio 640.12](https://github.com/dortania/PatcherSupportPkg/blob/9c788bb8b46702bec3ac0f5d9078dfabf0364c04/Universal-Binaries/14.5/System/Library/Extensions/AppleUSBAudio.kext/Contents/MacOS/AppleUSBAudio).

| Opcode | Function | Request | Observed reply | Evidence |
|---|---|---|---|---|
| `0x00` | Protocol version? | - | Argument becomes `0x0106`, no payload | Guess |
| `0x01` | Unknown | - | 4 bytes, `01 00 00 00` | Bench |
| `0x03`-`0x06` | Unknown | - | One 32-bit little-endian value each, respectively `0x62`, `0x00`, `0x02`, `0x41` | Bench |
| `0x07` | Device information? | - | 40 bytes. Offsets 32-35 contain `00 05 06 02`, matching the reversed revision digits. | Guess |
| `0x08` | Device identifiers? | - | Declares 8 bytes, `ac 05 00 00 1a f0 00 00`. The next two bytes are `50 26` (bcdDevice). | Guess |
| `0x09` | `--headset-id` | - | 32-bit little-endian iPHS ID. Can be zero with a headset attached if it is not an Apple headset. | Apple + bench |
| `0x0C` | `--disable-eq` | Payload `00 01 00 01 00 01 00 00` | `01 01 01 01` even for a single selector | Apple + bench |
| `0x0D` | `--eq-status` | - | 20 bytes. Flat EQ flags at offsets 0, 5 and 10 (48 kHz, 192 kHz, mic). | Bench |
| `0x17` | `--eu-off` / `--eu-on` | Argument 0 for full gain, 1 for −6 dB | Empty acknowledgment | Apple + bench |
| `0x1B` | Unknown | - | One byte, `01` in both EU modes | Bench |
| `0x2D` | USB serial number | - | 32-bit little-endian length followed by 17 ASCII bytes, matching the USB serial. | Bench |
| `0x33` | `--query` | - | Factory EU mode in bit 0 of byte 0. (`01 00 00`). | Apple + bench |

Replies to `0x00`, `0x01`, `0x03`-`0x08`, `0x1B`, and `0x2D` were identical at idle and during playback in both EU modes.
In `0x08`, `0x05AC` matches the USB vendor ID.
The meaning of `0xF01A` is unknown.
The USB product ID is `0x110A`.

The other 49 opcodes returned no data, including the guessed EQ (`0x0B`) and runtime EU (`0x16`, `0x18`) queries.
We tested these only with argument zero and no payload.
The status meanings are unknown.

| Status | Opcodes |
|---|---|
| `0xFFFD` | `0x02`, `0x0A`-`0x0B`, `0x18`-`0x1A`, `0x26`, `0x2A` |
| `0xFFFE` | `0x16`, `0x2C`, `0x30`-`0x32` |
| `0xFFFF` | `0x0E`-`0x15`, `0x1C`-`0x25`, `0x27`-`0x29`, `0x2B`, `0x2E`-`0x2F`, `0x34`-`0x3F` |

**EQ readback.**
Each `01` at payload offset 1, 3 or 5 in `0x0C` set the corresponding flag in `0x0D`.
Pairs of `00 00` preserved existing flags, as did `01 00` in the first pair.
Cycling USB power cleared all three.
The flags track requests.
We measured less than 0.03 dB change in 48 kHz playback across 71 tones from 20 Hz to 20 kHz into nominal 33 Ω loads.
