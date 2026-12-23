# CS46L06

`cs46l06.py` controls the Apple USB-C headphone adapter via Linux hidraw.
Tested on the A2155 (`05ac:110a`, bcdDevice `26.50`).
Use `--list` to find the vendor interface and `-v` to show full reports and decoded reply headers.
Lower playback volume before switching to full gain.

## HID commands

Each 64-byte report contains a report ID (`01` out, `02` in), a one-byte opcode and three little-endian 16-bit fields for argument, status and payload length.
Payloads start at byte 8.
Replies echo the opcode and (usually) the argument.

The reply status should be read as a signed 16-bit integer.
The argument and length are unsigned.
Both tools show the hexadecimal value alongside the signed status in errors and verbose output, for example `-3 (0xFFFD)`.
The error meanings are inferred from the A2155's replies.

| Status | Hex | Interpretation |
|---|---|---|
| `1` | `0x0001` | Success |
| `-1` | `0xFFFF` | Apparently unknown opcode |
| `-2` | `0xFFFE` | Possibly a recognized but unavailable operation |
| `-3` | `0xFFFD` | Rejected argument or payload |

Of all 256 opcodes, 20 returned success with the requests below.
A dash denotes a zero argument and no payload.
The Apple commands and EQ names come from [AppleUSBAudio 640.12](https://github.com/dortania/PatcherSupportPkg/blob/9c788bb8b46702bec3ac0f5d9078dfabf0364c04/Universal-Binaries/14.5/System/Library/Extensions/AppleUSBAudio.kext/Contents/MacOS/AppleUSBAudio).

| Opcode | Function | Request | Observed reply | Evidence |
|---|---|---|---|---|
| `0x00` | Protocol version? | - | Argument becomes `0x0106`, no payload | Guess |
| `0x01` | Unknown | - | 4 bytes, `01 00 00 00` | Bench |
| `0x02` | Enters firmware update mode (DFU) | Argument `0x434C` (`'CL'`), no payload | Empty acknowledgment, then USB disconnect and re-enumeration as `05ac:f01a` | Observed |
| `0x03`-`0x05` | Unknown | - | One 32-bit little-endian value each, respectively `0x62`, `0x00`, `0x02` | Bench |
| `0x06` | P-256 point | Argument 0, 1 or 2 | 0 gives the length (`41 00 00 00` = 65 bytes). 1 and 2 give 56 and 9 bytes, respectively. | Bench |
| `0x07` | Device information? | - | 40 bytes. Offsets 32-35 contain `00 05 06 02`, matching the reversed revision digits. | Guess |
| `0x08` | DFU identifiers | - | Two little-endian 32-bit values matching the DFU VID and PID (`0x05AC`, `0xF01A`). The next two bytes beyond the declared 8 are `50 26` (bcdDevice). | Bench |
| `0x09` | `--headset-id` | - | 32-bit little-endian iPHS ID. Can be zero with a headset attached if it is not an Apple headset. | Apple + bench |
| `0x0A` | Prepare EQ mode 2 | One byte, `01`, `04` or `08` | Empty acknowledgment | Bench |
| `0x0B` | EQ selector? | One byte, `01`, `02`, `04` or `08` | Empty acknowledgment | Guess |
| `0x0C` | `--disable-eq` | Apple sends `00 01 00 01 00 01 00 00` | Four per-slot results, including on error | Apple + bench |
| `0x0D` | `--eq-status` | - | 20 bytes. EQ modes at offsets 0, 5, 10 and 15 (48 kHz, 192 kHz, mic, unknown). | Bench |
| `0x17` | `--eu-off` / `--eu-on` | Argument 0 for full gain, 1 for −6 dB | Empty acknowledgment | Apple + bench |
| `0x18` | Unknown | Argument 1, 2 or 3 | One byte, `00` for each selector | Bench |
| `0x1A` | Unknown | Argument 2 | One byte, `01` | Bench |
| `0x1B` | Unknown | - | One byte, `01` in both EU modes | Bench |
| `0x2D` | USB serial number | - | 32-bit little-endian length followed by 17 ASCII bytes, matching the USB serial. | Bench |
| `0x33` | `--query` | - | Factory EU mode in bit 0 of byte 0. (`01 00 00`). | Apple + bench |

Replies to `0x00`, `0x01`, `0x03`-`0x08`, `0x1B`, and `0x2D` were identical at idle and during playback in both EU modes.

**DFU interrupts playback.**
The argument `0x434C` spells `'CL'` in ASCII when read high byte first.
It may stand for Cirrus Logic.
The little-endian bytes on the wire are `4C 43`.
After `0x02` succeeded at `0x434C`, eight more requests through `0x4354` returned `-3` before the adapter disconnected in the same second.
About three seconds later the same serial appeared as `05ac:f01a` with a single DFU interface and no audio or HID.
A USB bus reset left the adapter in DFU.
Unplugging and reconnecting USB-C restored audio and HID as `05ac:110a`.

The DFU descriptor advertises upload support (`bmAttributes = 0x0F`) and a 4096-byte transfer size.
Both a direct [DFU_UPLOAD](https://www.usb.org/sites/default/files/DFU_1.1.pdf#page=25) of block 0 and `dfu-util -U` returned zero bytes.
A 64-byte request stalled with `errSTALLEDPKT`.
`DFU_CLRSTATUS` restored `dfuIDLE`.
These reads yielded no firmware image.

**`0x06` pages.**
Concatenating page 1 then page 2 produces a valid [uncompressed point](https://www.rfc-editor.org/rfc/rfc5480.html#section-2.2) starting with `04`.
Its purpose is unknown.

### EQ slots

`0x0C` takes four byte pairs.
In each slot, `00 00` preserved the mode and `00 01` selected mode 1.
Apple requests flat EQ on the first three slots.
`--eq-status` prints those three.
Use `-v` for the fourth.
Cycling USB power cleared all four modes.
We measured less than 0.03 dB change after Apple’s request across 71 tones from 20 Hz to 20 kHz at 48 kHz into nominal 33 Ω loads.

| Slot | Selector | `0x0C` payload offsets | `0x0D` mode offset | `00 02` after selector tests | `00 03` |
|---|---|---|---|---|---|
| 48 kHz | `01` | 0-1 | 0 | Accepted | Rejected |
| 192 kHz | `02` | 2-3 | 5 | Rejected | Rejected |
| Mic | `04` | 4-5 | 10 | Accepted | Rejected |
| Unknown | `08` | 6-7 | 15 | Accepted | Rejected |

After a USB power cycle the three named slots each rejected `00 02`.
Sending `0x0A` with payload `01` left the 48 kHz readback at 0.
A subsequent `0x0C` with `00 02` in the first pair changed it to 2.
On the mic slot, `0x0B` with payload `04` alone did not enable mode 2.
Sending `0x0A` with `04` did.
For 192 kHz, `0x0A` rejected `02` and `0x0B` accepted it.
Mode 2 remained unavailable.
The fourth slot's selector is inferred from the first sweep.

Requesting `00 02` in all four slots returned status `-3` and payload `01 00 01 01`.
All four modes stayed at 1.
Read `0x0D` to check what took effect.
We still measured a 1 kHz output in mode 2.
Its purpose remains unknown.

### USB playback rates

The A2155 enumerates at full speed (12 Mb/s).
All three USB configurations advertise the same synchronous OUT endpoint with `bInterval = 1`.
Each [1 ms frame](https://developerhelp.microchip.com/xwiki/bin/view/applications/usb/speeds-specs/full-speed/) can carry 192 bytes in 16-bit stereo or 288 bytes in packed 24-bit stereo.
Both limits work out to 48 kHz.
At 192 kHz their respective requirements would be 768 and 1152 bytes per frame.
The latter exceeds the full-speed limit of 1023 bytes for one isochronous endpoint.

Of the six rates tested through ALSA in configuration 2, the hardware accepted 48 kHz and rejected 44.1, 88.2, 96, 176.4 and 192 kHz.
These results and the live USB descriptors stayed the same throughout the selector tests.
This makes Apple's `EQ192Flat` name even more mysterious.

## Argument checks

With no payload, arguments 1-4 gave the same data as argument 0 for `0x01`, `0x03`-`0x05`, `0x07`-`0x09`, and `0x0D`: each echoed the argument.
`0x00` always replied with `0x0106` for these inputs.
`0x1B`, `0x2D` and `0x33` returned `-3` for arguments 1-4, as did `0x06` for 3 and 4.

The 13 opcodes below returned `-3` or `-2` at argument 0 both at idle and during playback.
All requests in this table had no payload.
**00** and **01** are one-byte replies with status `1`.
Negative values are statuses with no data.

| Opcode | Arg 0 | Arg 1 | Arg 2 | Arg 3 | Arg 4 |
|---|---|---|---|---|---|
| `0x02`, `0x0A`, `0x0B`, `0x26` | -3 | -3 | -3 | -3 | -3 |
| `0x16`, `0x30` | -2 | -2 | -2 | -2 | -2 |
| `0x18` | -3 | **00** | **00** | **00** | -3 |
| `0x19` | -3 | -2 | -2 | -2 | -3 |
| `0x1A` | -3 | -3 | **01** | -3 | -3 |
| `0x2A` | -3 | -3 | -2 | -3 | -3 |
| `0x2C`, `0x31`, `0x32` | -2 | -3 | -3 | -3 | -3 |

- The EU setter `0x17` returned `-3` for argument 2, leaving the measured gain unchanged.
- `0x19` and `0x2A` returned `-2` on the same selectors that succeeded for `0x18` and `0x1A`, respectively.
  The pattern held for 31 different payloads per selector.
  Neither success payload changed with playback, EU mode, hardware mute or flat EQ flags.
- With no payload, `0x09` and `0x0D` echoed arguments 0-255 and 57 additional 16-bit values with identical data.
  The same sweep found no additional selectors on `0x02`, `0x0A`, `0x0B`, `0x18`-`0x1B`, `0x26` or `0x2A`.
- With argument 0, we tried every one-byte payload on `0x02`, `0x0A`, `0x0B` and `0x26`.
  Only `0x0A` and `0x0B` succeeded, for the values listed above.
  Both accepted `01 00` and rejected `00 01` and `01 01`.
- `0x02` and `0x26` returned `-3` for all 31 payloads tried with each of 15 arguments.
  These included channel numbers, common sample rates, and EQ data.
- The high byte matters.
  `0x18` returned `-3` for `0x0101`-`0x0103` and `0x1A` returned it for `0x0102`, even though the low bytes alone worked.

The remaining 228 opcodes returned `-1` with argument 0 and no payload.
They span `0x0E`-`0x15`, `0x1C`-`0x25`, `0x27`-`0x29`, `0x2B`, `0x2E`-`0x2F` and `0x34`-`0xFF`.
All 228 still returned `-1` with payload `00` at arguments 0 and 1, and with payload `01 00 00 00` at argument 0.

### USB serial number

We tested `0x2C` as a possible serial setter with argument 0 and the `0x2D` reply format (4-byte length and 17 ASCII bytes).
Advancing the final letter by one returned `-2`, as did sending the original serial or no data.
Two immediate `0x2D` reads still gave the original serial.
After a USB power cycle, both the USB descriptor and `0x2D` matched the original.
No restore write was needed.

### Factory EU mode

Both `0x32` and `0x33` returned `-3` for arguments 1-4.
At argument 0, `0x32` returned `-2` with no data, the original three-byte profile, the value 1 as a 1-, 2- or 4-byte little-endian integer, and the profile with the EU bit cleared (`00 00 00`).
The profile remained `01 00 00` after a USB power cycle.
Startup gain was still EU ON.
As a control, `--eu-off` then raised the 1 kHz output by about 6 dB on both channels.
The purpose of `0x32` remains unknown.
