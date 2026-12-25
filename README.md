# CS46L06

`cs46l06.py` controls the Apple USB-C headphone adapter via Linux hidraw.
Tested on the A2155 (`05ac:110a`, bcdDevice `26.50`).
Use `--list` to find the vendor interface, `--info` for a read-only status summary, and `-v` to show full reports and decoded reply headers.
`cs46l06-control.py` speaks the same mailbox over Linux `usbfs` / UAC `AudioControl` MEM transfers and adds `dfu-status` / `dfu-exit` helpers for `05ac:f01a`.
Lower playback volume before switching to full gain.

## HVCI commands

Apple's newer macOS userspace USB audio daemon (`usbaudiod 750.4`, `AUASDCore/CS46L06Interface.swift`, macOS 15.6.1 `24G90`) and DFU updater (`UARPUpdaterServiceDFU 1207.140.2`, `AppleAccessoryManager`) identify this 64-byte mailbox protocol as **HVCI** (`C46L06HVCICommandResponse`, `HVCI_APP_DETACH_TO_DFU`), presumably standing for **HID Vendor Command Interface**.
The same frames can be sent either over vendor HID (Usage Page `0xFF00`, Usage `1`) or over UAC2/3 `AudioControl` MEM requests (`0x4944` `'ID'` → `EJVTDMDG`, `0x554C` `'UL'` → `HMEMLOCK`/`HMEMUNLK`, `0x4843` `'HC'`).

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
The Apple commands and EQ names come from [AppleUSBAudio 640.12](https://github.com/dortania/PatcherSupportPkg/blob/9c788bb8b46702bec3ac0f5d9078dfabf0364c04/Universal-Binaries/14.5/System/Library/Extensions/AppleUSBAudio.kext/Contents/MacOS/AppleUSBAudio), `usbaudiod 750.4`, and `UARPUpdaterServiceDFU 1207.140.2` (macOS 15.6.1 `24G90`).
Across all shipping macOS host binaries inspected (`AppleUSBAudio`, `usbaudiod`, `UARPUpdaterServiceDFU`, `accessoryupdaterd`, and the remaining `MobileAccessoryUpdater` XPC services), only five HVCI opcodes are used: `0x02`, `0x09`, `0x0C`, `0x17`, and `0x33`.
On non-iPhone hosts, `usbaudiod` explicitly disables EU mode (`"Turning L06 EU mode off because this is not an iPhone"`) while leaving it enabled on iPhone.

| Opcode | Function | Request | Observed reply | Evidence |
|---|---|---|---|---|
| `0x00` | HVCI protocol version? (`--info`) | - | Argument becomes `0x0106`, no payload | Guess |
| `0x01` | Unknown | - | 4 bytes, `01 00 00 00` | Bench |
| `0x02` | `HVCI_APP_DETACH_TO_DFU` | Argument `0x434C` (`'CL'`), no payload | Empty acknowledgment, then USB disconnect and re-enumeration as `05ac:f01a` | Apple + bench |
| `0x03`-`0x05` | Unknown | - | One 32-bit little-endian value each, respectively `0x62`, `0x00`, `0x02` | Bench |
| `0x06` | P-256 point | Argument 0, 1 or 2 | 0 gives the length (`41 00 00 00` = 65 bytes). 1 and 2 give 56 and 9 bytes, respectively. | Bench |
| `0x07` | Device information (`--info`) | - | 40 bytes (static across USB power cycles). Offsets 32-35 contain `00 05 06 02`, matching `bcdDevice` `26.50` unpacked as `2.6.5.0` (reversed). | Apple + bench |
| `0x08` | DFU identifiers (`--info`) | - | Two little-endian 32-bit values matching the DFU VID and PID (`0x05AC`, `0xF01A`). The next two bytes beyond the declared 8 are `50 26` (bcdDevice). | Bench |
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

**DFU and OTP updates (`UARPUpdaterServiceDFU`).**
In macOS 15.6.1 (`24G90`), `UARPUpdaterServiceDFU` (`1207.140.2`) handles firmware updates for `A2049` / `A2049-DFU` (USB-C to 3.5 mm adapter) and `A3046` / `A3046-DFU` (USB-C EarPods), plus `-SIM`/`-DFUSIM` simulator variants.
Its `-[USBDFUUpdater hvciAppDetachToDfuCmd]` method logs `HVCI_APP_DETACH_TO_DFU`, matches the vendor HID (`DeviceUsagePage = 0xFF00`, `DeviceUsage = 1`), and sends the four bytes `01 02 4C 43` via `IOHIDDeviceSetReport(kIOHIDReportTypeFeature, reportID=1, length=4)`.
The argument `0x434C` spells `'CL'` in ASCII when read high byte first (wire bytes `4C 43`), which presumably stands for Cirrus Logic.

About three seconds later the adapter appears as `05ac:f01a` with a single DFU interface (`FE:01:02`) and no audio or HID.
The DFU descriptor advertises `bmAttributes = 0x0F` (`canDnload | canUpload | manifestationTolerant | willDetach`), `wDetachTimeOut = 100 ms`, `wTransferSize = 4096`, and `bcdDFUVersion = 0x0101`.
A USB bus reset leaves the adapter in DFU; unplugging and reconnecting USB-C restores audio and HID as `05ac:110a`.

`UARPUpdaterServiceDFU` unpacks `bcdDevice` nibble-by-nibble into a four-part `UARPVersion` (`0x2650` → `2.6.5.0`), matching the reversed version bytes at `0x07[32..35]`.
It also defines three vendor/class extensions beyond standard USB DFU requests (`0x00`-`0x06`):

| `bmRequestType` | `bRequest` | Updater method | Notes |
|---|---|---|---|
| `0x21` | `0x07` | `dfuDetachToAppCmd` | `DFU_DETACH_TO_APP` from `dfuIDLE (2)` to reboot back to app mode (`05ac:110a`) without power-cycling USB-C (`cs46l06-control.py dfu-exit`). |
| `0x21` | `0x0A` | `dfuSetVersionCmdMajor:minor:release:build:` | Packed 4-nibble version in `wValue`; unused in production code (simulator helper). |
| `0xA1` | `0x0B` | `dfuGetVersionCmdMajor:minor:release:build:` | Reads 4 version bytes; gated on `simulator == 1`. |

**Do not send experimental `DFU_DNLOAD` payloads!**
The updater classes (`DfuOtp*`, `USBAudioAsset`, `-[UARPUSBDFUAccessory sendBurnCommand:length:]`) show that CS46L06 updates are **incremental OTP burns**: each UARP payload is split into `[4B header, 4B word_count N, N*4 bytes]` blocks logged as `"Sending BASH command data"`, burned one block at a time via `DFU_DNLOAD` (`0x21/0x01`), a zero-length `DFU_DNLOAD`, and `DFU_GETSTATUS` polling through `dfuMANIFEST (7)` back to `dfuIDLE (2)`.
Payload selection picks the smallest version strictly greater than `activeFW`.
No public MobileAsset catalog is currently published on `mesu.apple.com` for `com.apple.MobileAsset.UARP.A2049`, `A2155`, or `A3046` (HTTP 403, whereas other known UARP accessories such as `A2968` return 200).

Both a direct [DFU_UPLOAD](https://www.usb.org/sites/default/files/DFU_1.1.pdf#page=25) of block 0 (`wLength = 4096`) and `dfu-util -U` returned zero bytes (`OK`, `dfuIDLE`).
A 64-byte request stalled with `errSTALLEDPKT`, and `DFU_CLRSTATUS` restored `dfuIDLE`.
This shows the bootloader validates `wLength` against `wTransferSize` (4096) before returning an empty transfer, yielding no firmware image.

**`0x06` pages.**
Concatenating page 1 then page 2 produces a valid [uncompressed point](https://www.rfc-editor.org/rfc/rfc5480.html#section-2.2) starting with `04`.
The same point appears before and after a USB-C power cycle and on a second A2155, so it is a static shared key rather than an ephemeral or per-device key.
Its purpose is unknown: possibly authenticating factory/provisioning commands (maybe through opcode `0x26`?).

In the customary SEC 1 uncompressed form (`04 || X || Y`, 65 bytes):

```text
0433536d366fb3a144bc516eea930e9693de60cb5369fbd5a3cd08b142783fd717a157a4a3295b54cd8f26135c458563986631acbf89e90721a27576ad484a0a02
```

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
- With argument 0, we tried every one-byte payload on `0x02`, `0x0A`, `0x0B` and `0x26`.
  Only `0x0A` and `0x0B` succeeded, for the values listed above.
  Both accepted `01 00` and rejected `00 01` and `01 01`.
- `0x02` and `0x26` returned `-3` for all 31 payloads tried with each of 15 arguments.
  These included channel numbers, common sample rates, and EQ data.
- **Full 16-bit empty-payload sweep (all `28 * 65,536` = 1,835,008 requests):**
  Across all 28 recognized opcodes and every 16-bit argument (`0x0000`-`0xFFFF`), only `0x02 / 0x434C` differed from the small-argument baseline, ruling out other empty-payload 16-bit magic tokens or hidden selectors.
  The completed pass also clarifies firmware validation order and opcode structure:
  - `0x01`, `0x03`-`0x05`, `0x07`-`0x09`, and `0x0D` return unchanged data across all 65,536 arguments while echoing the argument; `0x00` always replies with `0x0106`.
  - `0x19` (`1..3`), `0x2A` (`2`), `0x2C` (`0`), `0x32` (`0`), and `0x31` (`0`) return `-3` for every other argument and `-2` *only* on those exact selectors (matching read counterparts `0x18`, `0x1A`, `0x2D`, and `0x33`, plus `0x31`), indicating argument validation runs before the lock/mode checks.
  - `0x16` and `0x30` return `-2` across all 65,536 arguments (i.e. fails before argument checks, or argument-ignoring).
  - `0x26` is the only opcode in `0x16`-`0x33` that returned `-3` rather than `-2` across all 65,536 empty-payload arguments, suggesting it is reachable in normal runtime and expects a non-empty structured payload.
  - `0x0C` returned `1` (`01 01 01 01`) across all 65,536 empty-payload arguments because the zero-padded 64-byte frame places `00 00` ("preserve mode") in all four slots without enforcing `length == 8`.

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
