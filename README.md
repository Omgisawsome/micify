# Micify

Micify mixes your physical microphone with audio from selected apps, such as Spotify or Opera, and sends the combined stream through VB-CABLE. Your normal microphone and speakers remain your main Windows input and output.

## 1. Install VB-CABLE first

1. Download **VB-CABLE Virtual Audio Device** from the [official VB-Audio website](https://vb-audio.com/Cable/).
2. Extract the downloaded ZIP file completely.
3. Right-click the appropriate `VBCABLE_Setup` program and choose **Run as administrator**.
4. Install the driver and restart Windows.

The restart is important. The official installer instructions require administrator mode and a reboot after installation.

## 2. Install Micify's Python dependencies

Install Python for Windows, then open PowerShell in this project folder and run:

```powershell
py -m pip install pyaudiowpatch numpy scipy keyboard pystray Pillow pyinstaller
```

Start Micify from source:

```powershell
py micify.py
```

## 3. Keep your normal Windows defaults

In **Settings → System → Sound**, leave these as your normal devices:

- **Default input:** the physical microphone you normally use.
- **Default output:** the speakers or headphones you normally use.

Do not make VB-CABLE your global Windows default unless you specifically want every application routed through it.

## 4. Configure Micify

Use the following device choices inside Micify:

| Micify setting | Select |
| --- | --- |
| **Physical Mic** | Your normal physical microphone |
| **Music / App Source** | The WASAPI loopback entry for **Realtek Digital Output** |
| **My Headphones (Monitor Out)** | Your normal speakers or headphones |
| **Virtual Mic Out** | **CABLE Input (VB-Audio Virtual Cable)** |

Never select CABLE Input as both the Music / App Source and Virtual Mic Out. That would create an audio feedback loop.

## 5. Route Spotify, Opera, or another music app

1. Start the app so it appears in the Windows Volume mixer.
2. Open **Settings → System → Sound → Volume mixer**.
3. Find Spotify, Opera, or the app whose audio you want to mix.
4. Set that app's **Output device** to **Realtek Digital Output**.
5. Leave Fortnite and other game audio on your normal speakers/headphones so Micify does not capture them.

Micify captures the Realtek Digital Output loopback and passes that audio to your selected monitor device, so you can still hear it normally.

## 6. Use the combined stream in Fortnite or another app

In the game, voice-chat program, recording program, or other app that should receive the combined microphone and music stream, set its microphone/input device to:

**CABLE Output (VB-Audio Virtual Cable)**

The names are intentionally opposite sides of the same virtual cable:

- Micify writes the mix to the playback device named **CABLE Input**.
- Games and voice apps read the mix from the recording device named **CABLE Output**.

Use the large **Send Music to Mic** button or the default **F9** global hotkey to mute/unmute only the music sent through the virtual microphone. Your physical microphone and personal music monitor remain active.

## Settings and tray behavior

Micify saves device selections, volume levels, ducking controls, and the hotkey to:

```text
%APPDATA%\Micify\config.json
```

Closing the window minimizes Micify to the Windows notification area. Use **Exit** from the tray menu to stop it completely.

## Build a standalone executable

```powershell
pyinstaller --noconsole --onefile --name Micify --hidden-import=_portaudiowpatch --hidden-import=keyboard._winkeyboard --hidden-import=pystray._win32 --hidden-import=scipy.signal micify.py
```

The executable is created in `dist\`. The `build\` and `dist\` directories are generated artifacts and are intentionally excluded from this repository.

