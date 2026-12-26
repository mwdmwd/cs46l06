# CS46L06

> TL;DR: to disable EU mode, run `./cs46l06.py --eu-off`, or send `01 17 00 00 00 00 ...` (64 bytes in total) to the adapter's `hidraw` device (`01 17 01 00 ...` restores EU mode).

Tools and protocol documentation for the Apple USB-C to 3.5 mm Headphone Jack Adapter (Cirrus Logic CS46L06, USB `05ac:110a`, tested on EU A2155 units with `bcdDevice` `26.50`).

- **[cs46l06.py](cs46l06.py)**: GNU/Linux `hidraw` controller (pure Python stdlib for all CLI flags) with an interactive Textual TUI ([cs46l06_tui.py](cs46l06_tui.py), optional `textual` dependency).
- **[cs46l06-control.py](cs46l06-control.py)**: Android/Termux and GNU/Linux `usbfs` controller speaking the same HVCI mailbox over UAC2/3 `AudioControl` MEM transfers, plus `repair`, `dfu-status`, and `dfu-exit` helpers for `05ac:f01a`.
- **[cs46l06_eq.py](cs46l06_eq.py)**: Q2.30 hardware biquad encoder and EqualizerAPO / AutoEq parser shared by both tools.

## Quick start

> Lower playback volume before disabling EU mode (`+6 dB` immediately).
> Runtime EU gain (`0x17`) and hardware EQ (`0x0A`-`0x0D`) are stored in RAM and reset to factory defaults on USB power loss.
> Both USB hardware volume (`FU2`) and EU mode (`0x17`) sit **after** the EQ in the DSP chain, so always use `--eq-preamp` (or Auto-Preamp in the TUI) when boosting above `0 dB` to prevent digital clipping.

### GNU/Linux (`hidraw`)

```sh
# Interactive EQ & EU-mode TUI (default on a TTY; requires textual)
./cs46l06.py

# Disable / restore EU volume limit (-6 dB factory setting on A2155)
./cs46l06.py --eu-off
./cs46l06.py --eu-on

# Read-only status summary (firmware, jack, EU default, EQ, iPHS)
./cs46l06.py --info

# Load an inline 3-band hardware PEQ (mode 4, up to 7 biquads on 48k/192k/mic, 3 on slot4)
./cs46l06.py --eq-preamp -4.0 --eq-peq ls:105:+3.5:0.71 pk:3000:-4.0:2.0 hs:10000:-2.0:0.71

# Load an EqualizerAPO / AutoEq preset file
./cs46l06.py --eq-file headphone-autoeq.txt

# Select built-in ROM preset 0..4 (mode 2) or restore flat EQ (mode 1)
./cs46l06.py --eq-preset 4
./cs46l06.py --disable-eq
```

**Interactive TUI controls:**
Drag numbered band handles (`1`-`7`) directly on the frequency-response plot to adjust frequency and gain (`Shift` for `0.1 dB` fine steps).
Double-, middle-, or `Ctrl`-click open space to spawn a new `PK` band, right-click to toggle ON/OFF (`Shift`+right-click for filter type), and use the scroll wheel to adjust `Q` (`Shift`+scroll for fine gain).
Press `F1` or `?` for the full keyboard cheat sheet, `a` for Auto-Preamp, `l` for Live Apply, `F2` to upload, `F3`/`F4` to load/save EqualizerAPO files, `F8`/`e` for EU mode, and `Ctrl+P` to switch Textual themes.

**Non-root GNU/Linux permissions (`udev`):**
Add a rule such as `/etc/udev/rules.d/99-cs46l06.rules` and replug the adapter (or run `sudo udevadm control --reload-rules && sudo udevadm trigger`):

```udev
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="05ac", ATTRS{idProduct}=="110a", TAG+="uaccess"
```

### Android / Termux (`usbfs` / UAC MEM)

Keep `cs46l06-control.py` (and `cs46l06_eq.py` if using EQ commands) in your Termux home directory.
Stop playback before running `--detach`:

```sh
python cs46l06-control.py --su list
python cs46l06-control.py --su --detach diag
python cs46l06-control.py --su --detach eu-off
python cs46l06-control.py --su --detach eq-peq --eq-preamp -4 --eq-peq ls:105:+3.5:0.71 pk:3000:-4:2
python cs46l06-control.py --su --detach eq-file --eq-file headphone-autoeq.txt
python cs46l06-control.py --su --detach eq-preset --eq-preset 4
python cs46l06-control.py --su --detach eq-flat
```

Without root, Android USB permission grants should also work via `termux-usb -l` and `--termux /dev/bus/usb/BBB/DDD`, but this was not tested.
On GNU/Linux, `cs46l06-control.py --detach` works over `usbfs` identically (oscilloscope-verified on A2155 for `eq-flat`, `eq-peq`, `eq-file`, and `eq-preset`).

---

## HVCI protocol reference

Apple's macOS userspace USB audio daemon (`usbaudiod 750.4`, `AUASDCore/CS46L06Interface.swift`, macOS 15.6.1 `24G90`) and DFU updater (`UARPUpdaterServiceDFU 1207.140.2`, `AppleAccessoryManager`) identify this 64-byte mailbox protocol as **HVCI** (`C46L06HVCICommandResponse`, `HVCI_APP_DETACH_TO_DFU`), presumably standing for **HID Vendor Command Interface**.
The same frames can be sent either over vendor HID (Usage Page `0xFF00`, Usage `1`) or over UAC2/3 `AudioControl` MEM requests (`0x4944` `'ID'` → `EJVTDMDG`, `0x554C` `'UL'` → `HMEMLOCK`/`HMEMUNLK`, `0x4843` `'HC'`).

Each 64-byte report contains a report ID (`01` out, `02` in), a one-byte opcode, and three little-endian 16-bit fields for argument, status, and payload length.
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
Across all shipping macOS and iOS host binaries inspected (`AppleUSBAudio` 640.12 on macOS 14.5 and 910.2 in the iOS 27.3.1 `24C101` `iPhone16,1` kernelcache, `usbaudiod` on macOS 15.6.1 `24G90` and iOS 27.3.1, `UARPUpdaterServiceDFU` on macOS 15.6.1 and iOS 26.1 `23B85`, `accessoryupdaterd`, the remaining `MobileAccessoryUpdater` XPC services, and iOS 27.3.1 audio HAL plugins), only five HVCI opcodes are used: `0x02`, `0x09`, `0x0C`, `0x17`, and `0x33` (and zero references to the static `0x06` P-256 key bytes or the remaining opcodes appear in any of them, including the full 72 MB iOS 27.3.1 kernelcache).
On non-iPhone hosts, `usbaudiod` explicitly disables EU mode (`"Turning L06 EU mode off because this is not an iPhone"`) while leaving it enabled on iPhone.
In the same iOS 27.3.1 kernelcache, `AppleMikeyBusAudio` (`AppleCS46L0xDevice`, covering the MikeyBus siblings `CS46L04`/`CS46L05`/`CS46L07`) logs `UL ASRC` and `DL ASRC` status alongside `EqCfg`, `MaxNumberFilters`, `MinCoefficientValue`/`MaxCoefficientValue`, and `EU_Compliant`, corroborating the internal ASRC and biquad EQ architecture measured below.

| Opcode | Function | Request | Observed reply | Evidence |
|---|---|---|---|---|
| `0x00` | HVCI protocol version? (`--info`) | - | Argument becomes `0x0106`, no payload | Guess |
| `0x01` | Unknown | - | 4 bytes, `01 00 00 00` | Bench |
| `0x02` | `HVCI_APP_DETACH_TO_DFU` | Argument `0x434C` (`'CL'`), no payload | Empty acknowledgment, then USB disconnect and re-enumeration as `05ac:f01a` | Apple + bench |
| `0x03`-`0x05` | Unknown | - | One 32-bit little-endian value each, respectively `0x62`, `0x00`, `0x02` | Bench |
| `0x06` | P-256 public key | Argument 0, 1 or 2 | 0 gives the length (`41 00 00 00` = 65 bytes). 1 and 2 give 56 and 9 bytes, respectively. Static shared key across two A2155 units. | Bench |
| `0x07` | Device/firmware info (`--info`) | - | 40 bytes (`10 × uint32` LE), identical across two A2155 units. Offsets 32-35 contain `00 05 06 02`, matching `bcdDevice` `26.50` (`2.6.5.0`, reversed). | Apple + bench |
| `0x08` | DFU identifiers (`--info`) | - | Two little-endian 32-bit values matching the DFU VID and PID (`0x05AC`, `0xF01A`). Bytes 16-17 of the report contain `50 26` (`bcdDevice`) written past the declared reply length of 8. | Bench |
| `0x09` | `--headset-id` | - | 32-bit little-endian iPHS ID. Can be zero with a headset attached if it is not an Apple headset. | Apple + bench |
| `0x0A` | Stage EQ preset | `{ u16 slot, u32 preset_id }` (`slot` `01`/`04`/`08`, `preset_id` `0..4`) | Empty acknowledgment; arms mode `2` for that slot | Bench |
| `0x0B` | Load custom EQ coefficients | `{ u16 slot, u8 offset, u8 count, u32 words[] }` (`slot` `01`/`02`/`04`/`08`, `count <= 13`) | Empty acknowledgment; arms mode `4` for that slot (`offset + count <= 35` on 48k/192k/Mic, `<= 15` on Slot 4) | Bench |
| `0x0C` | `--disable-eq` / Select EQ mode | Four `[u8 b0, u8 mode]` pairs; Apple sends `00 01 00 01 00 01 00 00` | Four per-slot results, including on error. `mode` accepts `0` (preserve), `1` (flat), `2` (preset), `4` (custom). | Apple + bench |
| `0x0D` | `--eq-status` | - | 20 bytes: four 5-byte slots `[u8 mode, u32 active_preset_id]` (48 kHz, 192 kHz, mic, slot 4). | Bench |
| `0x17` | `--eu-off` / `--eu-on` | Argument 0 for full gain, 1 for −6 dB | Empty acknowledgment | Apple + bench |
| `0x18` | Unknown | Argument 1, 2 or 3 | One byte, `00` for each selector | Bench |
| `0x1A` | Unknown | Argument 2 | One byte, `01` | Bench |
| `0x1B` | Jack presence (`--info`) | - | One byte: `00` with jack empty, `01` with TRS load or TRRS headset | Bench |
| `0x2D` | USB serial number | - | 32-bit little-endian length followed by 17 ASCII bytes, matching the USB serial. | Bench |
| `0x33` | `--query` | - | Factory EU mode in bit 0 of byte 0. (`01 00 00`). | Apple + bench |

Replies to `0x00`, `0x01`, `0x03`-`0x08`, `0x1B`, and `0x2D` were identical at idle and during playback in both EU modes.

### DFU and OTP updates (`UARPUpdaterServiceDFU`)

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

### Static `0x06` key, cross-unit comparison, and USB topologies

**`0x06` P-256 public key.**
Concatenating page 1 then page 2 produces a valid [uncompressed point](https://www.rfc-editor.org/rfc/rfc5480.html#section-2.2) starting with `04`.
The same point appears before and after a USB-C power cycle and on a second A2155, so it is a static shared key rather than an ephemeral or per-device key.
Its purpose is unknown: possibly authenticating factory/provisioning commands (maybe through opcode `0x26`?).

In customary SEC 1 uncompressed form (`04 || X || Y`, 65 bytes):

```text
0433536d366fb3a144bc516eea930e9693de60cb5369fbd5a3cd08b142783fd717a157a4a3295b54cd8f26135c458563986631acbf89e90721a27576ad484a0a02
```

**Cross-unit comparison (`0x07` and reply buffers).**
Comparing two distinct A2155 units (different 17-character `0x2D` USB serial numbers, both `bcdDevice` `26.50`), every other read-only HVCI reply and all 673 bytes of USB descriptors were identical, including all 65 bytes of `0x06` and all 40 bytes of `0x07`.
`0x07` is therefore model/firmware metadata (ten little-endian `uint32` words) rather than per-device unique data:

```text
9e 5b 81 e4  cc 0b 00 00  cf 11 00 00  01 00 00 00  09 00 00 00
02 00 00 00  00 00 00 00  00 00 00 00  00 05 06 02  42 08 41 a6
```

Words `3` (`1`), `5` (`2`), and `6` (`0`) match `0x01`, `0x05`, and `0x04`, and word `8` (`00 05 06 02`) contains firmware version `2.6.5.0`; the remaining words (`0xe4815b9e`, `3020`, `4559`, `9`, `0xa6410842`) are unidentified.

The firmware explicitly zeroes its 64-byte reply buffer before every reply: issuing a 56-byte `0x06(1)` read immediately before short reads (`0x01`, `0x33`) or error replies (`-1`, `-2`, `-3`) leaves all trailing bytes zero.
The trailing `50 26` (`bcdDevice`) at report offsets `16..17` in `0x08` is therefore written by the `0x08` handler itself past its declared reply length of 8 bytes.

**HID framing, UAC MEM, and USB configurations.**
The HID report descriptor (42 bytes) declares only Output Report ID 1 (63 bytes) and Input Report ID 2 (63 bytes), with no Feature reports.
On Linux hidraw, both `HIDIOCSFEATURE` (4, 8, or 64 bytes) and short 4-byte Output writes execute HVCI commands and queue replies on Interrupt IN Report 2, matching `UARPUpdaterServiceDFU`'s 4-byte Feature `SET_REPORT`.
`HIDIOCGFEATURE` for Report ID 2 returns a hardcoded stub string `03 "Get Report\0"`.

Over UAC `AudioControl` MEM (`cs46l06-control.py`), unlocking `'UL'` with `HMEMUNLK` only enables the `'HC'` mailbox transport itself (writing `HMEMLOCK` does not re-lock it); all `-2` opcodes (`0x16`, `0x19`, `0x2A`, `0x2C`, `0x30`-`0x32`) remained `-2`, and `0x26` remained `-3`.
Read-only HVCI replies (`0x00`-`0x05`, `0x09`, `0x0D`, `0x18`, `0x1A`, `0x1B`, `0x33`) were identical across all three USB configurations: Config 1 (UAC 2.0, FU2 playback gain `−60` to `0 dB` in `0.5 dB` steps), Config 2 (UAC 3.0 BADD), and Config 3 (UAC 3.0 Full).

**Jack states and USB topologies.**
Across unplugged, stereo TRS load, and Samsung CTIA TRRS headset states, `0x1B` was the only HVCI opcode that changed (`00` unplugged, `01` with either TRS or TRRS; `0x09` remained zero for the non-Apple TRRS headset):

- **Unplugged (`0x1B = 00`):** all three configurations collapse to 1 interface (`100 mA`, vendor HVCI HID on `EP 0x86` only, no audio or Consumer Control).
- **Stereo TRS (`0x1B = 01`):** 4 interfaces (`300 mA`, stereo 16/24-bit 48 kHz playback OUT on `EP 0x02`, Config 2 BADD subclass `0x21` Stereo Headphones, plus Consumer Control and HVCI HID).
- **TRRS headset (`0x1B = 01`):** 5 interfaces (`300 mA`, adds mono 16/24-bit 48 kHz capture IN on `EP 0x83`, Config 2 BADD subclass `0x24` Headset).
  Both UAC2 and UAC3 Full also expose a hardware **sidetone** mixer path (`Mic Input Terminal 4 -> FU 7 -> Mixer Unit 8 -> FU 2 -> Output Terminal 3`), exposed by ALSA as `Sidetone Mixing`.

## Onboard DSP EQ

Four HVCI opcodes (`0x0A`-`0x0D`) control a 4-slot DSP EQ engine.
Cycling USB power clears all four modes to `0`.
On `0x0C`, Apple requests flat EQ on the first three slots (`00 01 00 01 00 01 00 00`); less than 0.03 dB change after that request was measured across 71 tones from 20 Hz to 20 kHz at 48 kHz into nominal 33 Ω loads.

| Slot | `0x0A`/`0x0B` selector | `0x0C` pair offsets | `0x0D` 5-byte slot offset | `0x0A` presets (mode `2`) | `0x0B` max words (mode `4`) |
|---|---|---|---|---|---|
| 48 kHz | `0x0001` | 0-1 | 0 | `0..4` | 35 (7 × 5) |
| 192 kHz | `0x0002` | 2-3 | 5 | None (rejected) | 35 (7 × 5) |
| Mic | `0x0004` | 4-5 | 10 | `0..4` | 35 (7 × 5) |
| Slot 4 (sidetone?) | `0x0008` | 6-7 | 15 | `0..4` | 15 (3 × 5) |

- **`0x0A` (Stage built-in preset):** 6-byte payload `{ u16 slot, u32 preset_id }` (bytes `6..` and request `arg`/`length` ignored).
  Accepts `preset_id` `0..4` on slots `0x01`, `0x04`, and `0x08` (rejects `0x02` = 192 kHz).
  Calling `0x0A` arms mode `2` for that slot without changing `0x0D`; committing mode `2` via `0x0C` updates `0x0D` bytes `+1..+4` of that 5-byte slot to the active little-endian `preset_id`.
- **`0x0B` (Load custom RAM coefficients):** payload `{ u16 slot, u8 start_word, u8 count, u32 words[count] }` (`arg` and header `length` ignored).
  Accepts all four slots, `count <= 13` per report (`4 + 13 × 4 = 56` bytes, fitting one 64-byte HVCI report), arbitrary 32-bit word values, and exact bounds `start_word + count <= 35` (7 biquads × 5) for 48 kHz, 192 kHz, and Mic, and `<= 15` (3 biquads × 5) for Slot 4.
  On a fresh boot, mode `4` is rejected by `0x0C` on all slots; even a single `0x0B` call (including `count = 0`) arms mode `4` for that slot, including 192 kHz.
- **`0x0C` (Select EQ mode):** four `[u8 b0, u8 mode]` pairs (`b0` accepts all `0..255`; scope checks across `0..255` showed no effect on L/R channel routing or ~1 ms mode-switch step time).
  `mode` accepts only powers of two: `0` (preserve), `1` (flat), `2` (built-in preset from `0x0A`), and `4` (custom RAM from `0x0B`).
  Requesting an unarmed or invalid mode returns status `-3` with four per-slot result bytes (`01` ok, `00` rejected) and leaves all four modes unchanged.
  Read `0x0D` to check what took effect.

### Oscilloscope verification (`0x0A` presets & `0x0B` hardware PEQ)

Measured into a stereo test load on a 12-bit oscilloscope (1 MSa/s raw captures, synchronous DFT across 40 Hz-20 kHz, symmetric on both L and R):

- **Biquad coefficient format (`0x0B`, mode `4`):** signed two's-complement **Q2.30** (`+1.0 = 0x40000000`, range `[-2.0, +2.0)`).
  Each 5-word section uses Cirrus-style ordering `[+b0, +b1, -a1, -a2, +b2]` (positive feedback sign convention):

  ```text
  y[n] = w0*x[n] + w1*x[n-1] + w4*x[n-2] + w2*y[n-1] + w3*y[n-2]
  H(z) = (w0 + w1*z^-1 + w4*z^-2) / (1 - w2*z^-1 - w3*z^-2)
  ```

- **Cascade & shadow buffering:** all 7 biquads (words `0..34`) run in series on both channels.
  RAM initializes to zero at boot (muting audio in mode `4`), so unused stages must be set to unity `[0x40000000, 0, 0, 0, 0]`.
  `0x0B` writes to staging RAM without affecting live audio until `0x0C` (`00 04`) commits it.
- **Internal DSP clock (`fs_dsp`) & on-chip ASRC:** while a 10,000 Hz tone played at 10,000 Hz exactly, sweeping the exact zero of `H(z) = 0.5*(1 + z^-2)` (which lies at `fs_dsp / 4`) revealed that the internal biquad clock runs slightly above 48 kHz and varies per unit:
  - Unit A: `-64.5 dB` notch at `12,245 Hz` → **`fs_dsp ≈ 48,980 Hz`** (`+2.04%`).
  - Unit B: `-46.4 dB` notch around `12,165 Hz` → **`fs_dsp ≈ 48,660 Hz`** (`+1.38%`).
  The ~320 Hz (`0.65%`) unit-to-unit difference confirms a crystal-less free-running internal oscillator bridged to the synchronous 48 kHz USB stream by an on-chip ASRC.
  On Unit A (17 tones, 200 Hz-20 kHz):
  - Single `-12.0 dB` RBJ peak @ `1000 Hz`, `Q = 2.0`: `0.179 dB` RMS error when designed for `48,000 Hz`, dropping to **`0.030 dB` RMS** (`0.055 dB` max; `-12.011 dB` @ 1 kHz) when designed for `48,980 Hz`.
  - 3-stage cascade (`+4 dB` low-shelf @ 300 Hz, `-10 dB` peak @ 1500 Hz `Q = 3`, `-6 dB` high-shelf @ 4 kHz): `0.121 dB` RMS at `48,000 Hz`, dropping to **`0.0235 dB` RMS** (`0.056 dB` max) at `48,980 Hz`.
- **Signal chain & headroom:** measured at 1 kHz (`−1.0 dBFS` input) on Unit A:

  ```text
  USB Audio (48 kHz) → DL ASRC (~48.7-49.0 kHz) → 7-band biquad EQ (0x0B)
    → 0 dBFS output saturation → USB FU2 volume (−60..0 dB) & EU 0x17 (−6 dB) → DAC/amp
  ```

  - **Hardware volume (`FU2`) sits *after* the EQ:** boosting `+5 dB` at `−1 dBFS` hard-clipped (`THD = −15.0 dB`, `H3 = −15.1 dB`), and lowering ALSA volume by `−6 dB` or `−12 dB` preserved the same `−15.3`/`−15.4 dB` clipping distortion scaled down.
    `--eq-preamp` (or upstream digital attenuation) is therefore mandatory whenever a PEQ curve boosts above 0 dB.
  - **EU mode (`0x17`) also sits *after* the EQ:** boosting `+5 dB` in `0x0B` with EU ON hard-clipped at the EU ON full-scale ceiling (`THD = −15.0 dB`) rather than reaching EU OFF voltage (`+5.77 dB` at `−7 dBFS` into the 33 Ω load).
  - **Inter-stage headroom:** compensating boost-then-cut stages (net `0 dB`) stayed completely clean (`THD = −38.1 dB`) up through **`+12.0 dBFS`** intermediate level and clipped immediately at **`+12.5 dBFS`** (`THD = −31.1 dB`), showing **exactly 2 guard bits (`+12.04 dB`, `4×` full scale)** between biquad stages, with clean hard saturation (no wrap-around) at the cascade output.
- **Built-in Apple presets (`0x0A` `0..4`, mode `2`):**
  - `P0`, `P1`, `P2`: flat (`±0.06 dB`, 200 Hz-20 kHz).
  - `P3`: flat below 1 kHz, with upper-mid/treble dips at **`3 kHz` (`−2.93 dB`)** and **`9 kHz` (`−4.16 dB`)** (`−2.37 dB` @ 8 kHz).
  - `P4`: full acoustic curve (identical L/R) with bass boost peaking **`+3.86 dB` @ `80 Hz`** (`+2.80 dB` @ 40 Hz, `+3.69 dB` @ 100 Hz), a deep **`−15.3 dB` notch @ `3 kHz`**, and a **`−7.5 dB` dip @ `7 kHz`** (`−6.0 dB` @ 6 kHz).
  - Slot 4 (`0x08`, 3 biquads / 15 words) aligns with the hardware sidetone mixer path exposed in TRRS mode (not measured).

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

## Opcode sweep and argument checks

With no payload, arguments 1-4 gave the same data as argument 0 for `0x01`, `0x03`-`0x05`, `0x07`-`0x09`, and `0x0D`: each echoed the argument.
`0x00` always replied with `0x0106` for these inputs.
`0x1B`, `0x2D`, and `0x33` returned `-3` for arguments 1-4, as did `0x06` for 3 and 4.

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
  Neither success payload changed with playback, EU mode, hardware mute, or flat EQ flags.
- With argument 0, we tried every one-byte payload on `0x02`, `0x0A`, `0x0B`, and `0x26`.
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
They span `0x0E`-`0x15`, `0x1C`-`0x25`, `0x27`-`0x29`, `0x2B`, `0x2E`-`0x2F`, and `0x34`-`0xFF`.
All 228 still returned `-1` with payload `00` at arguments 0 and 1, and with payload `01 00 00 00` at argument 0.

### Locked write tests (`0x2C` serial & `0x32` factory EU mode)

- **USB serial (`0x2C`):** tested as a possible serial setter with argument 0 and the `0x2D` reply format (4-byte length and 17 ASCII bytes).
  Advancing the final letter by one returned `-2`, as did sending the original serial or no data.
  Both the USB descriptor and `0x2D` stayed unchanged across a power cycle.
- **Factory EU mode (`0x32`):** both `0x32` and `0x33` returned `-3` for arguments 1-4.
  At argument 0, `0x32` returned `-2` with no data, the original three-byte profile, `1` as a 1-, 2-, or 4-byte little-endian integer, and the profile with the EU bit cleared (`00 00 00`).
  The factory profile stayed `01 00 00` across a power cycle (`--eu-off` still raised output by ~6 dB).

## Development & license

```sh
make format   # ruff format (line-length 100 via pyproject.toml)
make check    # ruff check . && basedpyright . && python3 -m unittest -v test_cs46l06.py
```

Licensed under the **GNU Affero General Public License v3.0 or later** ([LICENSE](LICENSE)).

## Dedication

May the person at Apple who came up with the idea of removing the 3.5 mm jack from the iPhone, starting the industry-wide snowball, be condemned to a lifetime of stepping on Legos.
