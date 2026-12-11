# Architecture – iOS Macro Studio

## 1. Overview

This document explains how the dashboard, TrollVNC connection and Python macro engine work together.

The application has two separate ways of communicating with the iPhone:

- The browser uses TrollVNC's built-in noVNC viewer for the live screen preview and direct interaction.
- The Python backend uses `vncdotool` to capture frames, find image templates and send scripted taps or swipes.

Both connections use TrollVNC, but they have different jobs.

## 2. System Architecture

```text
                         User
                          |
                          v
                  Browser Dashboard
                   127.0.0.1:5055
                          |
               Flask server / server.py
                          |
           +--------------+---------------+
           |                              |
           v                              v
     Live screen preview              Macro controls
           |                              |
           v                              v
      noVNC iframe                    MacroRunner
           |                         (Python thread)
           |                              |
           v                              v
  TrollVNC HTTP viewer              VNCWorker queue
       port 5801                          |
           |                              v
           |                        vncdotool client
           |                              |
           +-------------+----------------+
                         |
                         v
                 TrollVNC on iPhone
                    RFB port 5901
                         |
                         v
                       iPhone
```

The browser loads the noVNC page directly from TrollVNC. The noVNC viewer then connects to the iPhone's RFB service. Separately, the Python VNC worker connects to the same RFB service for macro screenshots and input.

## 3. Main Components

### 3.1 Flask Backend – `server.py`

`server.py` runs the local Flask application and provides the API used by the dashboard.

It handles:

- Serving the dashboard page.
- Returning connection and macro status.
- Applying VNC performance settings.
- Providing a still frame for template capture.
- Saving and deleting image templates.
- Loading and saving the macro script.
- Starting and stopping macro execution.
- Returning execution logs.

The Flask server listens on `127.0.0.1:5055`.

### 3.2 Browser Interface – `static/index.html`

The front end contains the live iPhone panel, template capture controls, macro editor, performance settings and execution logs.

It communicates with Flask using local API requests.

The interface lets me:

- View the iPhone through the embedded noVNC viewer.
- Switch between live viewing and template capture.
- Select a screen area and save it as a PNG template.
- Edit, save, run and stop the Python macro.
- View connection status, capture performance and macro logs.

### 3.3 TrollVNC and noVNC

TrollVNC provides remote screen access to the iPhone.

The browser preview uses two ports:

- Port `5801` serves the HTTP noVNC viewer page.
- Port `5901` provides the VNC/RFB connection used by the viewer.

The dashboard embeds TrollVNC's `/novnc/vnc.html` page directly. It does not embed the HTTP landing page because that page only provides viewer launch options.

The browser viewer is separate from the Python macro connection. Changing the noVNC quality or compression settings affects the browser preview, not the Python screenshot-matching connection.

### 3.4 VNCWorker

`VNCWorker` manages the Python connection to TrollVNC using `vncdotool`.

It runs on its own worker thread and processes VNC operations through a queue. This keeps VNC operations on one thread rather than allowing different parts of the application to use the client at the same time.

It is responsible for:

- Connecting and reconnecting to the iPhone's VNC service.
- Capturing the latest screen frame.
- Keeping the latest decoded image available for the macro engine.
- Sending taps and swipes.
- Applying VNC encoding, JPEG quality and pixel-format settings.
- Tracking frame count, capture rate and frame age.

The Python connection is used for macro image matching and scripted input. It is not the browser's live-viewer pipeline.

### 3.5 MacroRunner

`MacroRunner` runs the Python macro in a separate worker thread.

When a macro starts, the runner provides helper functions that the script can use:

- `find_image()`
- `tap_image()`
- `wait_for_image()`
- `tap()`
- `swipe()`
- `sleep()`
- `log()`
- `stop_requested()`

The runner also manages the stop event and reports macro messages and errors through the dashboard log.

### 3.6 OpenCV Image Matching

The macro engine uses OpenCV to compare saved image templates against the latest VNC frame.

The process works as follows:

1. A screen area is captured and saved as a PNG template.
2. The macro requests a template by name.
3. The template and current screen frame are converted to grayscale.
4. `cv2.matchTemplate()` compares the template against the current frame.
5. The best match score is checked against the requested threshold.
6. If a match is found, its position and centre coordinates are returned.
7. `tap_image()` can then tap the centre of the matching area.

The macro engine caches loaded templates and match results for the current frame to avoid repeating the same work when the screen has not changed.

## 4. Two VNC Connections

The live preview and macro engine use separate connections:

| Connection | Purpose | Port |
|---|---|---|
| Browser noVNC | Live screen preview and direct interaction | HTTP `5801`, RFB/WebSocket `5901` |
| Python `vncdotool` | Screenshot capture, image matching and scripted input | RFB `5901` |

This separation allows the browser to use TrollVNC's own noVNC viewer while Python handles image processing and macro actions.

It also means that both connections use the same iPhone VNC service, so device-side capture and network performance can affect both while a macro is running.

## 5. Macro Execution Flow

1. The user writes or edits the macro in the dashboard.
2. The dashboard sends the script to Flask.
3. Flask saves the script under `scripts/macro.py`.
4. When Run is selected, Flask passes the script to `MacroRunner`.
5. `MacroRunner` executes the script in a separate thread and provides the macro helper functions.
6. Image helpers request the latest frame from `VNCWorker` and compare it with saved templates using OpenCV.
7. When a macro requests a tap or swipe, the action is added to the VNC worker queue.
8. `VNCWorker` sends the input through `vncdotool` to TrollVNC.
9. Macro messages and errors are shown in the dashboard log.
10. The user can request the macro to stop from the dashboard.

## 6. Template Capture and Storage

When template capture is selected, the dashboard requests a fresh frame from the Python VNC connection.

The selected screen area is cropped in the browser and sent to Flask as image data. Flask validates the template name and image dimensions, then saves the image as a PNG in the local `templates/` directory.

The macro refers to a template by its name without the `.png` extension.

Templates are local runtime data and are not included in the source repository by default.

## 7. Performance Settings

The application has separate settings for the browser viewer and the Python macro connection.

Browser noVNC settings include JPEG quality and compression level.

Python VNC settings include:

- Tight or Hextile encoding.
- VNC JPEG quality.
- Automatic or RGB565 pixel format.
- Idle and macro screenshot sampling rates.

The VNC worker reuses the latest decoded frame for image matching. It also caches template data and match results for a frame. This avoids repeatedly decoding or matching the same unchanged screen.

Changing the TrollVNC output scale can change the screen dimensions, so templates should be captured again after changing the scale.

## 8. Security and Local Access

The Flask server binds to `127.0.0.1:5055` and does not provide user authentication.

The macro runner executes the supplied Python script using `exec()`. Macro code runs with the permissions of the Windows user running the application; it is not isolated in a security sandbox.

For this reason, the dashboard is intended for local use only. Only run macros you trust, and do not expose the Flask server to other devices or the public internet.
