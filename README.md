# iOS Macro Studio

A local Windows dashboard I built to view and control an iPhone through TrollVNC and run Python macros using image matching.

The dashboard provides a live iPhone preview, lets me capture parts of the screen as image templates, and includes a Python macro editor to write, save, run and stop automation scripts.

The macro engine uses OpenCV to compare the current screen with saved image templates. When a match is found, the script can tap the matching area or perform other actions such as swipes.

## What it does

- Shows the iPhone screen using TrollVNC's built-in noVNC viewer.
- Lets me click the live screen to interact with the device.
- Captures selected screen areas and saves them as PNG image templates.
- Provides a browser-based editor for writing and saving Python macros.
- Runs and stops macros from the dashboard.
- Uses OpenCV template matching to find images on the screen.
- Supports image detection, taps, swipes, waits and execution logs.
- Shows the VNC connection status, screen resolution, capture rate and frame age.
- Includes settings for VNC encoding, image quality and capture rate.

The live browser preview and the Python macro engine use separate VNC connections to TrollVNC. The noVNC viewer handles the live preview, while the Python connection is used for screenshots, image matching and scripted input.

## Technologies Used

| Component | Technology |
|---|---|
| Backend | Python and Flask |
| Interface | HTML, CSS and JavaScript |
| Device connection | TrollVNC / VNC |
| Browser viewer | noVNC |
| Python VNC client | vncdotool |
| Image processing | OpenCV, NumPy and Pillow |
| Macro execution | Python |

## Connection and Ports

| Port | Purpose |
|---|---|
| `5055` | iOS Macro Studio dashboard |
| `5801` | TrollVNC HTTP page used to load the noVNC viewer |
| `5901` | TrollVNC VNC/RFB connection used by noVNC and the Python macro client |

The dashboard runs locally at:

```text
http://127.0.0.1:5055
```

The noVNC page is loaded from TrollVNC's `/novnc/vnc.html` page. Its browser connection uses the RFB port (`5901`), not the HTTP page port (`5801`). The Python `vncdotool` client also connects to port `5901`, using its own connection for macro screenshots and actions.

## Requirements

- Windows for the included `.bat` setup scripts.
- Python 3.10 or newer.
- An iPhone running TrollVNC.
- The PC and iPhone on the same trusted Wi-Fi network, or a USB connection with `iproxy`.
- The Python packages listed in `requirements.txt`.

## Setup on Windows

### 1. Install dependencies

Run the dependency installer once:

```powershell
.\install_dependencies.bat
```

This creates a `.venv` folder and installs the packages from `requirements.txt`.

### 2. Start TrollVNC

Start TrollVNC on the iPhone. For example:

```sh
trollvncserver -p 5901 -H 5801 -s 0.75 -F 24
```

The available command-line options can differ between TrollVNC builds, so check `trollvncserver -h` on the device before using the scale and frame-rate options.

### 3. Connect over Wi-Fi

Connect the iPhone and PC to the same trusted Wi-Fi network. In PowerShell, set the iPhone's current Wi-Fi IP address:

```powershell
$env:IOS_VNC_HOST="192.168.1.105"
$env:IOS_VNC_PORT="5901"
$env:IOS_VNC_HTTP_PORT="5801"
.\start_dashboard.bat
```

Replace `192.168.1.105` with the iPhone's actual IP address. `iproxy` is not needed for this setup.
For the first run, you can also use `setup_and_run.bat` after setting these environment variables; it installs the dependencies and starts the dashboard.

### 4. Connect over USB

Pair and trust the iPhone with Windows. Forward both the VNC and HTTP viewer ports using `iproxy`. Keep each command running in its own terminal:

```powershell
iproxy.exe 5901 5901
```

```powershell
iproxy.exe 5801 5801
```

Then start the dashboard with the local forwarded ports:

```powershell
$env:IOS_VNC_HOST="127.0.0.1"
$env:IOS_VNC_PORT="5901"
$env:IOS_VNC_HTTP_PORT="5801"
.\start_dashboard.bat
```

### 5. Open the dashboard

Open this address in your browser:

```text
http://127.0.0.1:5055
```

## Using Templates and Macros

### Capture an image template

1. Open the live iPhone screen in the dashboard.
2. Select **Capture template**.
3. Drag over the button or image you want the macro to recognise.
4. Give the template a unique name and save it.

Templates are saved locally as PNG files in the `templates/` folder. The folder is created automatically when the application starts.

### Write and run a macro

The dashboard includes a Python editor for `scripts/macro.py`. You can edit the script, save it, run it and request it to stop from the interface.

The macro engine provides these helper functions:

| Function | Purpose |
|---|---|
| `find_image(name, threshold=0.82)` | Finds a saved image template and returns its match details, or `None` |
| `tap_image(name, threshold=0.82, timeout=0)` | Waits for a template and taps its centre when found |
| `wait_for_image(name, threshold=0.82, timeout=30)` | Waits for a template without tapping it |
| `tap(x, y)` | Taps the given screen coordinates |
| `swipe(x1, y1, x2, y2, duration=0.4)` | Performs a swipe between two points |
| `sleep(seconds)` | Waits while allowing a stop request to be checked |
| `log(message)` | Adds a message to the dashboard log |
| `stop_requested()` | Checks whether the user has requested the macro to stop |

Use the template name shown in the dashboard without the `.png` extension. Coordinates use the iPhone screen dimensions reported by the VNC connection.

The included `scripts/macro.py` is an example macro and expects the template names listed in its comments. Capture matching templates on your own device before running it.

## Performance Settings

The dashboard has separate settings for the browser's noVNC viewer and the Python macro VNC connection.

- **noVNC quality and compression** affect the live browser preview.
- **VNC encoding, JPEG quality and pixel format** affect the Python connection used for macro screenshots and input.
- **Macro screenshot sampling** controls how often the Python side requests frames while a macro is running.
- **TrollVNC output scale and frame-rate cap** are configured on the iPhone. Recapture templates after changing the output scale because the screen dimensions may change.

Actual performance depends on the iPhone, TrollVNC capture and encoding, connection quality, Windows decoding and OpenCV processing. The selected FPS is a target and does not guarantee that exact rate.

## Project Structure

```text
ios_macro_studio/
│
├── server.py
├── static/
│   └── index.html
├── scripts/
│   └── macro.py
│
├── requirements.txt
├── setup_and_run.bat
├── start_dashboard.bat
├── install_dependencies.bat
├── README.md
├── ARCHITECTURE.md
│
└── templates/          # Created locally for captured image templates
```

## Limitations

- The application depends on TrollVNC being available on the iPhone.
- The live preview and Python macro functions use separate VNC connections.
- Image matching depends on the saved template, screen scale, resolution and matching threshold.
- Changes to the app layout or screen scale may require new templates.
- The macro engine uses image matching rather than OCR or visual understanding, so it may not recognise an element if its appearance changes significantly.
- Performance depends on device capture, VNC encoding, network conditions and image processing.

## Security

The Flask dashboard binds to `127.0.0.1:5055` and is intended for local use. It does not include user authentication.

**Only run macros that you trust.** The macro runner executes Python code using `exec()` in the application process. This is not a sandbox, and a macro can access resources available to the Windows user running the dashboard.

Do not expose the dashboard to the public internet or bind it to `0.0.0.0`. Keep TrollVNC ports on a trusted connection, and do not publish VNC passwords, private screen templates or other personal data.
