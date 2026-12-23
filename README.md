# CS46L06

`cs46l06.py` controls the Apple USB-C headphone adapter via Linux hidraw.
Tested on the A2155 (`05ac:110a`, bcdDevice `26.50`).
Use `--list` to find the vendor interface and `-v` to show full reports.
Lower playback volume before switching to full gain.

## HID commands

Each 64-byte report contains a report ID (`01` out, `02` in), a one-byte opcode and three little-endian 16-bit fields for argument, status and payload length.
Payloads start at byte 8.
Replies echo the opcode and (usually) the argument.

Of all 256 opcodes, 17 returned success (`0x0001`) with the requests below.
A dash denotes a zero argument and no payload.
The Apple commands and EQ names come from [AppleUSBAudio 640.12](https://github.com/dortania/PatcherSupportPkg/blob/9c788bb8b46702bec3ac0f5d9078dfabf0364c04/Universal-Binaries/14.5/System/Library/Extensions/AppleUSBAudio.kext/Contents/MacOS/AppleUSBAudio).

| Opcode | Function | Request | Observed reply | Evidence |
|---|---|---|---|---|
| `0x00` | Protocol version? | - | Argument becomes `0x0106`, no payload | Guess |
| `0x01` | Unknown | - | 4 bytes, `01 00 00 00` | Bench |
| `0x03`-`0x05` | Unknown | - | One 32-bit little-endian value each, respectively `0x62`, `0x00`, `0x02` | Bench |
| `0x06` | P-256 point | Argument 0, 1 or 2 | 0 gives the length (`41 00 00 00` = 65 bytes). 1 and 2 give 56 and 9 bytes, respectively. | Bench |
| `0x07` | Device information? | - | 40 bytes. Offsets 32-35 contain `00 05 06 02`, matching the reversed revision digits. | Guess |
| `0x08` | Device identifiers? | - | Declares 8 bytes, `ac 05 00 00 1a f0 00 00`. The next two bytes are `50 26` (bcdDevice). | Guess |
| `0x09` | `--headset-id` | - | 32-bit little-endian iPHS ID. Can be zero with a headset attached if it is not an Apple headset. | Apple + bench |
| `0x0C` | `--disable-eq` | Payload `00 01 00 01 00 01 00 00` | `01 01 01 01` even for a single selector | Apple + bench |
| `0x0D` | `--eq-status` | - | 20 bytes. Flat EQ flags at offsets 0, 5 and 10 (48 kHz, 192 kHz, mic). | Bench |
| `0x17` | `--eu-off` / `--eu-on` | Argument 0 for full gain, 1 for −6 dB | Empty acknowledgment | Apple + bench |
| `0x18` | Unknown | Argument 1, 2 or 3 | One byte, `00` for each selector | Bench |
| `0x1A` | Unknown | Argument 2 | One byte, `01` | Bench |
| `0x1B` | Unknown | - | One byte, `01` in both EU modes | Bench |
| `0x2D` | USB serial number | - | 32-bit little-endian length followed by 17 ASCII bytes, matching the USB serial. | Bench |
| `0x33` | `--query` | - | Factory EU mode in bit 0 of byte 0. (`01 00 00`). | Apple + bench |

Replies to `0x00`, `0x01`, `0x03`-`0x08`, `0x1B`, and `0x2D` were identical at idle and during playback in both EU modes.
In `0x08`, `0x05AC` matches the USB vendor ID.
The meaning of `0xF01A` is unknown.
The USB product ID is `0x110A`.

**`0x06` pages.**
Concatenating page 1 then page 2 produces a valid [uncompressed point](https://www.rfc-editor.org/rfc/rfc5480.html#section-2.2) starting with `04`.
Its purpose is unknown.

**EQ readback.**
Each `01` at payload offset 1, 3 or 5 in `0x0C` set the corresponding flag in `0x0D`.
Pairs of `00 00` preserved existing flags, as did `01 00` in the first pair.
Cycling USB power cleared all three.
The flags track requests.
We measured less than 0.03 dB change in 48 kHz playback across 71 tones from 20 Hz to 20 kHz into nominal 33 Ω loads.

## Argument checks

With no payload, arguments 1-4 gave the same data as argument 0 for `0x01`, `0x03`-`0x05`, `0x07`-`0x09`, and `0x0D`: each echoed the argument.
`0x00` always replied with `0x0106` for these inputs.
`0x1B`, `0x2D` and `0x33` returned `0xFFFD` for arguments 1-4, as did `0x06` for 3 and 4.

The 13 opcodes below returned `0xFFFD` or `0xFFFE` at argument 0 both at idle and during playback.
All requests in this table had no payload.
**00** and **01** are one-byte replies with status `0x0001`.
FFFD and FFFE are status codes with no data.

| Opcode | Arg 0 | Arg 1 | Arg 2 | Arg 3 | Arg 4 |
|---|---|---|---|---|---|
| `0x02`, `0x0A`, `0x0B`, `0x26` | FFFD | FFFD | FFFD | FFFD | FFFD |
| `0x16`, `0x30` | FFFE | FFFE | FFFE | FFFE | FFFE |
| `0x18` | FFFD | **00** | **00** | **00** | FFFD |
| `0x19` | FFFD | FFFE | FFFE | FFFE | FFFD |
| `0x1A` | FFFD | FFFD | **01** | FFFD | FFFD |
| `0x2A` | FFFD | FFFD | FFFE | FFFD | FFFD |
| `0x2C`, `0x31`, `0x32` | FFFE | FFFD | FFFD | FFFD | FFFD |

- `0xFFFD` is consistent with a rejected argument.
  The known EU setter `0x17` also returned it for argument 2, leaving the measured gain unchanged.
- `0x19` and `0x2A` returned `0xFFFE` on the same selectors that succeeded for `0x18` and `0x1A`, respectively.
  The meaning of `0xFFFE` remains unknown.
  Neither success payload changed with playback, EU mode, hardware mute or flat EQ flags.
- At argument 0, a one-byte zero payload left all eight `0xFFFD` replies unchanged.
  The same held for 2, 4 and 8 zero bytes on `0x02`, `0x0A`, `0x0B` and `0x26`.
  Those four also returned `0xFFFD` for arguments 5-16 with no payload.
- The high byte matters.
  `0x18` returned `0xFFFD` for `0x0101`-`0x0103` and `0x1A` returned it for `0x0102`, even though the low bytes alone worked.

The remaining 228 opcodes returned `0xFFFF` with argument 0 and no payload.
They span `0x0E`-`0x15`, `0x1C`-`0x25`, `0x27`-`0x29`, `0x2B`, `0x2E`-`0x2F` and `0x34`-`0xFF`.

### USB serial number

We tested `0x2C` as a possible serial setter with argument 0 and the `0x2D` reply format (4-byte length and 17 ASCII bytes).
Advancing the final letter by one returned `0xFFFE`, the same status as an empty payload.
Two immediate `0x2D` reads still gave the original serial.
After a USB power cycle, both the USB descriptor and `0x2D` matched the original.
No restore write was needed.

### Factory EU mode

Both `0x32` and `0x33` returned `0xFFFD` for arguments 1-4.
At argument 0, `0x32` returned `0xFFFE` with either an empty payload or three zero bytes.
The latter tested whether clearing the EU bit in the three-byte `0x33` reply would change the default.
The profile remained `01 00 00` after a USB power cycle.
Startup gain was still EU ON.
As a control, `--eu-off` then raised the 1 kHz output by about 6 dB on both channels.
The purpose of `0x32` remains unknown.
